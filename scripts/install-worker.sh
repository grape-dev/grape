#!/usr/bin/env bash
# Grape Worker 绿色一键安装脚本（普通用户免 root 接入）
#
# 用法（凭据申请页生成，token 即 rta_ 凭据）：
#   curl -fsSL https://<grape主控>/api/runtime/install | bash -s -- \
#     --token <rta_...> \
#     [--server https://<grape主控>] \
#     [--device worker-01] \
#     [--dir ~/grape] \
#     [--root] \
#     [--engine auto|opencode|hermes|none]
#     [--service-name <unit-name>]
#
# 同机多 worker（Issue #3418）：每个安装目录是一个独立实例。systemd unit 名默认按实例
# 派生（普通 worker: runtime-agent-<dir 哈希>，沙箱: sandbox-worker-<cred_uid8>），
# 可用 --service-name 显式指定；停/启进程只作用于本实例（unit / PIDFile / venv 前缀 +
# 模块右边界），并在 /run/grape/worker-instances 登记，跨实例冲突 fail-fast。
#
# [同机多 cloud_worker spec §4.2] --type/--platform 已删除；--dir 保留（2026-11-12
# 用户裁定：恢复原有参数语义）：
#   - 凭据类型/平台由 whoami（GET /api/runtime/whoami, Bearer rta_）返回——
#     服务端是唯一事实源，用户命令不可能传错形态
#   - 安装目录按形态隔离: 普通 worker 默认 /opt/grape（非 root ~/grape）; 沙箱
#     worker 默认 /opt/grape-cw/<cred_uid8>/（每凭据全量独立——升级/回滚/venv
#     互不影响）；用户显式传 --dir 时按用户目录安装（沙箱不再追加 cred_uid8）
#   - --device 保留（两类 worker 共用，指示 worker 运行在哪台机器）
#
# 流程：
#   1. 从主控公开端点下载运行包 grape-worker.tar.gz（无需鉴权，包内无敏感信息）
#   2. 解压到普通用户家目录（默认 ~/grape，--dir 可改）
#   3. 建 venv + 安装最小依赖
#   4. 写入接入配置（凭据 token + 主系统地址，权限 600）
#   5. codearts 目录信任预配置（无 TTY 不再因 folder-trust 闸门致命退出）
#   6. 后台启动 runtime-agent（免 root，nohup/setsid；root 时自动用 systemd）
#   7. 启动后自动注册到主控系统（RuntimeAgent registered；无引擎时也注册成功）
#
# 幂等：重复执行安全（复用已有目录/venv，仅更新代码与配置并重启）。
# 执行引擎（opencode/hermes/codearts 等）不由本脚本安装（Issue #1884）：
# 用户自行安装即可，worker 启动自动发现并注册；运行中装好引擎无需重启（周期重注册）。
set -euo pipefail

# #2790/#2789：容器常注入 PYTHONPATH=/app，会遮蔽 venv site-packages / 安装目录 src，
# 导致 `python -m src.domains.runtime.engine.agent` 或 `grape` 报 ModuleNotFoundError。
# 安装/升级/启动全程不依赖外部 PYTHONPATH：先清空，再显式 cd 到安装目录。
#
# Issue #4479（反馈 15527）：PYTHONHOME 指向异版本运行时（如 codearts python3.12，
# 而 venv 是 python3.11）会让解释器初始化就加载错版本 re/_sre，报
# `AssertionError: SRE module mismatch`——崩溃早于任何用户代码，只能在此剥离。
# 本脚本自身进程先净化；生成的 `$VENV/bin/grape` 包装入口与 start-worker.sh 各自
# 再净化一次，覆盖 agent shell 继承污染的场景。
unset PYTHONPATH
unset PYTHONHOME


# pgrep/pkill -f 匹配的是完整命令行，venv 绝对路径里的正则元字符必须先转义。
# 回滚限域 / 停旧实例 / 启动存活判定 / 重启 四处复用同一字面量，集中一处避免改漏。
_SED_ESCAPE_BRE='s/[.[\*^$]/\\&/g'

# ===== 参数解析 =====
TOKEN="${TOKEN:-}"
SERVER=""
DEVICE=""
INSTALL_DIR=""
ROOT_MODE=0
SERVICE_NAME_ARG="${SERVICE_NAME:-}"
WITH_ANDROID_TOOLCHAIN="${GRAPE_INSTALL_ANDROID_TOOLCHAIN:-0}"
_DIR_ARG_EXPLICIT=0

while [ $# -gt 0 ]; do
  case "$1" in
    --token)   TOKEN="$2"; shift 2 ;;
    --server)  SERVER="$2"; shift 2 ;;
    --device)  DEVICE="$2"; shift 2 ;;
    --dir)     INSTALL_DIR="$2"; _DIR_ARG_EXPLICIT=1; shift 2 ;;
    --service-name) SERVICE_NAME_ARG="$2"; shift 2 ;;
    --with-android-toolchain) WITH_ANDROID_TOOLCHAIN=1; shift ;;
    --root)    ROOT_MODE=1; shift ;;
    # [spec §4.2] --type/--platform 已删除（whoami 派生）——显式报错引导而非
    # 静默忽略，防旧文档命令装错形态。--dir 保留（原有参数，2026-11-12 裁定）。
    --type|--platform)
      echo "[install-worker] Error: $1 removed (credential form is derived from server whoami) -- use: --token <rta_...> --server <url> [--device name] [--dir install-dir] [--engine auto|opencode|hermes|none] [--root]" >&2; exit 1 ;;
    --*=*) echo "[install-worker] Error: equals-form not supported ($1) -- use space separation: ${1%%=*} <value>" >&2; exit 1 ;;
    *) echo "Unknown argument: $1"; echo "Usage: --token <rta_...> [--server URL] [--device name] [--engine auto|opencode|hermes|none] [--root] (arguments use space separation, no --x=y)"; exit 1 ;;
  esac
done
# ===== 工具函数 =====
log() { echo "[install-worker] $*"; }
fail() { echo "[install-worker] Error: $*" >&2; exit 1; }



if [ -z "$TOKEN" ]; then
  fail "Missing --token (rta_ credential, generated on the controller WebUI Workers page)"
fi
if [ "$(id -u)" = "0" ]; then
  ROOT_MODE=1
fi
if [ -z "$SERVER" ]; then
  SERVER="https://grape.example.com"
  log "No --server given, using default $SERVER (add --server https://<your-controller> if wrong)"
fi
SERVER="${SERVER%/}"
# 设备名：主机名小写，非字母数字替换为 -，清理首尾 -。
# 不要直接调 hostname：精简镜像/沙箱里没有该命令，而本脚本是 set -euo pipefail，
# 一条 127 就会让整个自动升级失败（实测 rc=127，stderr=hostname: command not found
# —— 服务端 h-90c96d41e662 vs 设备 h-6aedab5afaf2 的自动升级连环重试就是这么来的）。
# 探测顺序：hostname → /proc/sys/kernel/hostname → uname -n → python socket → 时间戳兜底。
if [ -z "$DEVICE" ]; then
  _host_raw=""
  if command -v hostname >/dev/null 2>&1; then
    _host_raw="$(hostname 2>/dev/null || true)"
  fi
  if [ -z "$_host_raw" ] && [ -r /proc/sys/kernel/hostname ]; then
    _host_raw="$(cat /proc/sys/kernel/hostname 2>/dev/null || true)"
  fi
  if [ -z "$_host_raw" ]; then
    _host_raw="$(uname -n 2>/dev/null || true)"
  fi
  if [ -z "$_host_raw" ] && command -v python3 >/dev/null 2>&1; then
    _host_raw="$(python3 -c 'import socket;print(socket.gethostname())' 2>/dev/null || true)"
  fi
  if [ -z "$_host_raw" ]; then
    _host_raw="worker-$(date +%s 2>/dev/null || echo 0)"
  fi
  _host_slug="$(printf '%s' "$_host_raw" | tr 'A-Z' 'a-z' 2>/dev/null || true)"
  _host_slug="$(printf '%s' "$_host_slug" | sed 's/[^a-z0-9]/-/g; s/^-*//; s/-*$//' 2>/dev/null || true)"
  if [ -z "$_host_slug" ]; then
    _host_slug="unknown"
  fi
  DEVICE="worker-$_host_slug"
fi

# ===== whoami：凭据自述（服务端是唯一事实源）=====
# [同机多 cloud_worker spec §4.1] 用 token 调 whoami 拿 cred_type/platform/
# credential_id/credential_uid——安装形态、实例命名全部由服务端派生，不可能传错。
# HTTP status is captured separately (2026-12-07): `curl -f` collapsed every failure
# into "invalid or revoked", so an unreachable controller address (or an address ban)
# sent operators to the WebUI to re-issue a perfectly good credential. Reported case:
# the install task's --server was the public EIP, unreachable from the install machine,
# and the log said "Credential invalid or revoked".
_whoami_json=""
_whoami_code=""
_whoami_retry=""
if command -v curl >/dev/null 2>&1; then
  _whoami_body="$(mktemp 2>/dev/null || echo "/tmp/grape-worker-whoami-$$")"
  _whoami_code="$(curl -sS --connect-timeout 15 --max-time 30 -o "$_whoami_body" \
    -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
    "$SERVER/api/runtime/whoami" 2>/dev/null || true)"
  _whoami_json="$(cat "$_whoami_body" 2>/dev/null || true)"
  rm -f "$_whoami_body"
  _whoami_retry="$(printf '%s' "$_whoami_json" \
    | sed -n 's/.*"retry_after"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' | head -1)"
fi
if [ -z "$_whoami_json" ] || ! printf '%s' "$_whoami_json" | grep -q '"credential_id"'; then
  case "$_whoami_code" in
    429)
      fail "Controller is rate-limiting this host's address (HTTP 429 on $SERVER/api/runtime/whoami, auth-failure budget)${_whoami_retry:+ -- retry after ${_whoami_retry}s}; this is NOT a credential problem -- stop the stale worker/credential on the controller or wait out the ban" ;;
    401|403)
      fail "Credential invalid or revoked (HTTP $_whoami_code from $SERVER/api/runtime/whoami) -- regenerate the credential on the controller WebUI and retry" ;;
    ""|000)
      fail "whoami unreachable at $SERVER/api/runtime/whoami (no HTTP response) -- this machine cannot reach that controller address; check the --server value handed to the install task, network route and security group, then retry" ;;
    *)
      fail "whoami failed with HTTP $_whoami_code on $SERVER/api/runtime/whoami -- body: $(printf '%s' "$_whoami_json" | head -c 200)" ;;
  esac
fi
# 解析（不依赖 jq——sed 提取）
CRED_TYPE="$(printf '%s' "$_whoami_json" | sed -n 's/.*"cred_type"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
PLATFORM="$(printf '%s' "$_whoami_json" | sed -n 's/.*"platform"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
CRED_ID="$(printf '%s' "$_whoami_json" | sed -n 's/.*"credential_id"[[:space:]]*:[[:space:]]*\([0-9]*\).*/\1/p')"
if [ "$CRED_TYPE" != "worker" ] && [ "$CRED_TYPE" != "sandbox" ]; then
  fail "whoami returned invalid cred_type: '$CRED_TYPE' (only worker/sandbox supported)"
fi
if [ "$CRED_TYPE" = "sandbox" ] && [ -z "$PLATFORM" ]; then
  fail "whoami returned sandbox credential but platform is empty (server data abnormal)"
fi
# 实例键 [锚简化 2026-11-04 用户裁定]：credential_uid 前 8 位单锚——
# UUIDv4 全局唯一，跨主控天然不撞（复合锚 instance 段随 server_instance 退役而消解）
CRED_UID="$(printf '%s' "$_whoami_json" | sed -n 's/.*"credential_uid"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
CRED_KEY="$(printf '%s' "$CRED_UID" | cut -c1-8)"   # 凭据目录键=credential_uid 前 8 位
# worker 入口模块：普通=runtime.agent；沙箱=runtime.cloud_worker
WORKER_MODULE="src.domains.runtime.engine.agent"
[ "$CRED_TYPE" = "sandbox" ] && WORKER_MODULE="src.domains.runtime.engine.cloud_worker"
# systemd 服务名 + 注册成功日志标记（沙箱与普通 worker 区分，同机共存不互杀）
# 普通 worker 的服务名在下方「实例身份」段按安装目录派生（Issue #3418）：
# 写死 runtime-agent 时，同机第二个普通 worker 的 install/restart/rollback 会直接
# 作用到第一个 worker 的 unit（2026-11-19 某生产主机双 worker 互杀事故通道之一）。
SERVICE_NAME=""
REGISTER_LOG="RuntimeAgent registered"
if [ "$CRED_TYPE" = "sandbox" ]; then
  SERVICE_NAME="sandbox-worker-$CRED_KEY"
  REGISTER_LOG="cloud_worker registered"
fi
# pkill 匹配用转义模块名（src.runtime.agent 里的 . 是正则任意符）
WORKER_MODULE_ESC="$(printf '%s' "$WORKER_MODULE" | sed 's/\./\\./g')"
# 判活/pkill 用的模块正则：转义名 + 右边界。不带 ( |$) 时同前缀模块（如
# ...engine.agent_pool / cloud_worker_xxx）会被当成 worker 本身，误杀或误判活。
# 右边界用单引号拼接：`$` 必须以 ERE 锚点进模式，而不是经 shell 转义后变成字面 `$`。
WORKER_MODULE_PAT="${WORKER_MODULE_ESC}"'( |$)'

# 启动判活窗口（等进程出现）。原实现是固定 sleep 3：慢盘 / 首次装依赖时新 worker 还没
# 起来就被判「启动失败」并回滚，等于把一次成功的安装撤掉。取值口径：
#   * 上限要小于下方「等注册」窗口（普通 worker 10×3s=30s；沙箱 80×3s=240s）；
#   * 间隔 1s 只是采样粒度，避免 pgrep 空转；
#   * 15 / 1 为占位值，待真实冷启动耗时分布（P50/P95，含慢盘与首装依赖）实测后再定；
#     与平台心跳 RUNTIME_HEARTBEAT_INTERVAL=15 无语义关系，勿混用。
_AGENT_START_POLL_MAX=15
_AGENT_START_POLL_INTERVAL=1

# 安装目录 [spec §五 v2 用户裁定 2026-10-30; --dir 保留 2026-11-12 用户裁定]:
# - 普通 worker: 默认 /opt/grape（非 root ~/grape），--dir 可改（原有逻辑）
# - 沙箱 worker: 默认 /opt/grape-cw/<cred_uid8>/ ——每凭据全量独立(代码/venv/
#   备份/日志/配置), 升级回滚互不影响; pkill 按 venv 路径匹配天然限域,
#   跨实例误杀结构性消失。共享目录时代实测的三个全局破坏(tar 覆盖全实例
#   代码/回滚 rm src 影响他实例/单份 .upgrade-backup 被覆盖)全部消除。
# - 用户显式传 --dir（2026-11-12）: 沙箱也按用户目录安装（不再追加
#   cred_uid8 子目录）——用户自己保证目录独立性; 同机多实例场景建议用默认。
if [ "$CRED_TYPE" = "sandbox" ]; then
  if [ -n "$INSTALL_DIR" ]; then
    :  # 用户显式 --dir：尊重用户目录，沙箱不追加凭据键
  elif [ "$ROOT_MODE" = "1" ]; then
    INSTALL_DIR="/opt/grape-cw/$CRED_KEY"
  else
    INSTALL_DIR="$HOME/grape-cw/$CRED_KEY"
  fi
else
  if [ -z "$INSTALL_DIR" ]; then   # --dir 原有逻辑：未传时才落默认（基线守卫，沙箱线移植时曾丢失）
    if [ "$ROOT_MODE" = "1" ]; then
      INSTALL_DIR="/opt/grape"
    else
      INSTALL_DIR="$HOME/grape"
    fi
  fi
fi
INSTALL_DIR="${INSTALL_DIR%/}"
VENV="$INSTALL_DIR/.venv"

# 配置目录与文件——[实例全量独立 v2] 沙箱模式配置就在实例目录内(不再
# etc/workers 子目录); 普通 worker 不变(/etc/grape 或 ~/.grape)。
if [ "$CRED_TYPE" = "sandbox" ]; then
  CFG_DIR="$INSTALL_DIR/etc"
else
  # 普通 worker：默认目录沿用共享配置路径（/etc/grape / ~/.grape，存量零迁移）；
  # 显式 --dir 的自定义目录实例改配置随目录（$INSTALL_DIR/etc）——同机多实例互不共享
  # runtime.env/worker.version/model_gate_failures。显式 --dir 等于默认目录时仍走共享
  # 路径（判据同侧），安装日志明示。比较用规范化绝对路径（realpath 化尾斜杠/相对
  # 路径/符号链接），与读侧 os_adapter 的 normpath 口径对齐——`--dir /opt/grape/.`
  # 或相对 --dir 不得因字面量差异被写侧判自定义、读侧判默认。
  _norm_dir() { realpath -m -- "$1" 2>/dev/null || printf '%s' "$1"; }
  _DEFAULT_DIR="/opt/grape"
  [ "$ROOT_MODE" != "1" ] && _DEFAULT_DIR="$HOME/grape"
  if [ "$(_norm_dir "$INSTALL_DIR")" != "$(_norm_dir "$_DEFAULT_DIR")" ]; then
    CFG_DIR="$INSTALL_DIR/etc"
    log "Config dir: $CFG_DIR (custom install dir, instance-private)"
  elif [ "$_DIR_ARG_EXPLICIT" = "1" ]; then
    log "Config dir stays shared ($_DEFAULT_DIR mode) although --dir was passed explicitly"
  fi
  if [ -z "${CFG_DIR:-}" ]; then
    if [ "$ROOT_MODE" = "1" ]; then
      CFG_DIR="/etc/grape"
    else
      CFG_DIR="$HOME/.grape"
    fi
  fi
fi
# 写侧把生效配置目录落成事实（GRAPE_WORKER_CONFIG_DIR，专有键：仓内
# GRAPE_CONFIG_DIR 已有 CLI 契约缓存 / devbox configs 根 / 仓库根三种既有
# 语义消费者，同名键会被误读——读写单一事实源不得复用），worker 读侧
# （os_adapter/start-worker）只消费不推导。仅自定义目录实例导出：默认目录
# 安装沿用共享路径，不导出（不污染既有 GRAPE_CONFIG_DIR 消费者的解析）。
CFG_DIR_FACT="${CFG_DIR}"
if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ]; then
  export GRAPE_WORKER_CONFIG_DIR="$CFG_DIR_FACT"
fi
START_SCRIPT="$INSTALL_DIR/start-worker.sh"
ENV_FILE="$CFG_DIR/runtime.env"
VERSION_FILE="$CFG_DIR/worker.version"

# ===== 0. 实例身份 / 限域停止 / 实例注册表（Issue #3418）=====
# 一个安装目录 = 一个 worker 实例。实例身份由 INSTALL_DIR（沙箱还叠加 CRED_KEY）派生，
# 用于唯一 unit 名、PIDFile 归属校验、跨实例互斥登记——同一台机器上的任意多个
# 异构 worker（普通/沙箱、不同入口模块）长期共存互不影响。
regex_escape_path() {
  printf '%s' "$1" | sed 's/[][\\{}().*^$+?|]/\\&/g'
}
# 本实例 Python 进程的命令行模式（Issue #6503）：venv 解释器路径 + 解释器自报的、
# 落在实例目录内的真实路径。macOS framework Python 启动后会 re-exec 成 app bundle 内的
# 二进制，argv[0] 不再是 venv 路径；只用 venv 前缀做 pgrep/pkill 时对活进程全部空匹配
# ——判活看不到新起的 agent（误判「New agent failed to start」并回滚），停进程也杀不掉
# 旧 agent（遗留 ppid=1 孤儿）。候选由解释器自己报告（sys.executable /
# sys._base_executable 及 macOS app bundle 布局）。
# 限域边界（Issue #3418）：候选全为路径前缀，从不出裸模块名。实例目录内的候选可直接
# 交给 pgrep/pkill；实例目录外的 app bundle 是同机多实例共用的机器级二进制，由共享段
# 单独给出，命中后必须再按进程工作目录收窄（见 own_agent_pids）。
# 解释器自报的候选，每行 `<inside|shared><TAB><路径>`：
#   inside = 落在实例目录内，可直接交给 pgrep/pkill；
#   shared = 落在实例目录外的 macOS app bundle（re-exec 后的 argv[0]，机器级共享），
#   命中后由 own_agent_pids 按进程工作目录收窄。自报路径本身即 app bundle（不仅是
#   framework bin 推导目标）时它也是 re-exec 后的 argv[0]，必须直接归入共享段，否则
#   自报退化成空集。
#   自报是判活唯一的信息源，失败必须留痕（含退出码）再降级——静默退回 venv 单候选正是
#   #6503「空匹配判未启动」的复现路径。告警走 stderr：本函数 stdout 就是候选表本身。
_interpreter_argv0_paths() {
  local _err _out _rc=0
  if [ ! -x "$VENV/bin/python" ]; then return 0; fi
  _err="$(mktemp "${TMPDIR:-/tmp}/grape-own-pat.XXXXXX" 2>/dev/null || true)"
  if [ -z "$_err" ]; then
    mkdir -p "$INSTALL_DIR/data" 2>/dev/null || true
    _err="$INSTALL_DIR/data/.own-pat.$$.err"
  fi
  _out="$("$VENV/bin/python" - "$INSTALL_DIR" 2>"$_err" <<'PY_ARGV0'
import os, sys
_arg = (sys.argv[1] if len(sys.argv) > 1 else "").rstrip(os.sep)
root = os.path.realpath(_arg) if _arg else ""


def _bundle_of(path):
    # macOS app bundle 内的 re-exec 二进制本身就是 argv[0]；只有 framework bin
    # （<root>/Versions/<v>/bin/python）才向同版本 Resources/Python.app 推导。
    if path.endswith(os.sep + os.path.join("Python.app", "Contents", "MacOS", "Python")):
        return [path]
    return [os.path.join(os.path.dirname(os.path.dirname(path)),
                         "Resources", "Python.app", "Contents", "MacOS", "Python")]


cands = []
for base in (sys.executable, getattr(sys, "_base_executable", None) or ""):
    if not base:
        continue
    real = os.path.realpath(base)
    cands += [("inside", base), ("inside", real)]
    for path in (base, real):
        for bundle in _bundle_of(path):
            cands.append(("shared", bundle))
keep = []
for kind, cand in cands:
    if not os.path.exists(cand):
        continue
    if root and os.path.realpath(cand).startswith(root + os.sep):
        keep.append(("inside", cand))
    elif kind == "shared":
        keep.append(("shared", cand))
    # 实例目录之外的普通解释器路径不作候选：它不会成为 argv[0]，纳入只会放宽 pgrep 范围
for kind in ("inside", "shared"):
    for cand in sorted({c for k, c in keep if k == kind}):
        print(kind + "\t" + cand)
PY_ARGV0
)" || _rc=$?
  if [ "$_rc" -ne 0 ]; then
    log "Warning: interpreter self-report failed (exit $_rc: $(tail -n 1 "$_err" 2>/dev/null)) -- falling back to the venv path only; liveness may miss this instance's agent" >&2
  fi
  rm -f "$_err" 2>/dev/null || true
  [ -n "$_out" ] && printf '%s\n' "$_out"
  return 0
}
# 往限域 alternation 追加一个路径候选（已按项精确判重，含该路径则原样返回，空串从该候选起）
_pat_add() {
  local _pat="${1:-}" _cand="${2:-}" _esc _inner _rest _item="" _ch _next
  _esc="$(regex_escape_path "$_cand")"
  if [ -z "$_pat" ]; then printf '%s\n' "$_esc"; return 0; fi
  _inner="$_pat"
  case "$_inner" in
    "("*")") _inner="${_inner#(}"; _inner="${_inner%)}" ;;
  esac
  _rest="$_inner"
  while [ -n "$_rest" ]; do
    _ch="${_rest%"${_rest#?}"}"
    _rest="${_rest#?}"
    if [ "$_ch" = "\\" ] && [ -n "$_rest" ]; then
      _next="${_rest%"${_rest#?}"}"
      _rest="${_rest#?}"
      _item="$_item$_ch$_next"
      continue
    fi
    if [ "$_ch" = "|" ]; then
      if [ "$_item" = "$_esc" ]; then printf '%s\n' "$_pat"; return 0; fi
      _item=""
    else
      _item="$_item$_ch"
    fi
  done
  if [ "$_item" = "$_esc" ]; then printf '%s\n' "$_pat"; return 0; fi
  printf '(%s|%s)\n' "$_inner" "$_esc"
}
# 本实例 agent 的限域模式（Issue #6503），单次自报产出两行：
#   实例段 = venv 解释器路径 + 自报的、落在实例目录内的真实路径，可直接交给 pgrep/pkill；
#   共享段 = 机器级共享的 macOS app bundle（re-exec 后的 argv[0]，无候选时为空行）。
# 一次自报同时拼出两段，两条判据不会来自不同次解释器自报。
_own_agent_patterns_init() {
  local _inside _shared="" _kind _cand
  _inside="$(regex_escape_path "$VENV/bin/python")"
  while read -r _kind _cand; do
    [ -n "$_cand" ] || continue
    case "$_kind" in
      inside) _inside="$(_pat_add "$_inside" "$_cand")" ;;
      shared) _shared="$(_pat_add "$_shared" "$_cand")" ;;
    esac
  done <<EOF
$(_interpreter_argv0_paths)
EOF
  OWN_AGENT_INSIDE="$_inside"
  OWN_AGENT_SHARED="$_shared"
  _OWN_AGENT_PAT_LOADED=1
}
own_agent_patterns() {
  [ -n "${_OWN_AGENT_PAT_LOADED:-}" ] || _own_agent_patterns_init
  printf '%s\n' "$OWN_AGENT_INSIDE"
  printf '%s\n' "$OWN_AGENT_SHARED"
}
# 候选只能在 venv 就绪后计算：venv 在第 4 步才创建，脚本顶层初始化时
# $VENV/bin/python 尚不存在，自报会退化成 venv 单候选，macOS 共享 app bundle 段
# 为空，后续判活/停进程仍空匹配。venv 创建或重建后调用 reset 令缓存失效，随后
# 在父 shell 显式调用 _own_agent_patterns_init 重算（子 shell 内的赋值不回父 shell）。
_own_agent_patterns_reset() {
  _OWN_AGENT_PAT_LOADED=""
  OWN_AGENT_INSIDE=""
  OWN_AGENT_SHARED=""
}
if [ -z "${WORKER_INSTANCE_KEY:-}" ]; then
  # cksum 十进制短哈希：POSIX 可用、跨主机稳定；沙箱已按凭据目录隔离，键叠加 CRED_KEY
  if [ "$CRED_TYPE" = "sandbox" ]; then
    WORKER_INSTANCE_KEY="sandbox-${CRED_KEY:-$(printf '%s' "$INSTALL_DIR" | cksum | awk '{print $1}')}"
  else
    WORKER_INSTANCE_KEY="$(printf '%s' "$INSTALL_DIR" | cksum | awk '{print $1}')"
  fi
fi
_default_service_name() {
  if [ "$CRED_TYPE" = "sandbox" ]; then
    echo "sandbox-worker-${CRED_KEY}"
    return 0
  fi
  if [ -f /etc/systemd/system/runtime-agent.service ] \
     && grep -qxF "WorkingDirectory=$INSTALL_DIR" /etc/systemd/system/runtime-agent.service 2>/dev/null; then
    echo "runtime-agent"        # 存量部署零变更：既有 runtime-agent 就是本目录
    return 0
  fi
  echo "runtime-agent-${WORKER_INSTANCE_KEY}"
}
# unit 名随安装落进 runtime.env（GRAPE_WORKER_SERVICE_UNIT_NAME），
# 自动升级不传 --service-name 时仍按同名 unit 重装，避免按目录派生新建重复 unit。
SERVICE_NAME="${SERVICE_NAME_ARG:-${GRAPE_WORKER_SERVICE_UNIT_NAME:-$(_default_service_name)}}"
# unit 名合法性（Issue #3418 审查）：SERVICE_NAME 会被拼进 root 路径
# /etc/systemd/system/${SERVICE_NAME}.service 并传给 systemctl，只允许
# ^[A-Za-z0-9_.-]+$，防路径穿越与参数注入；非法值一律 fail-fast。
case "$SERVICE_NAME" in
  *[!A-Za-z0-9_.-]*) fail "invalid --service-name '$SERVICE_NAME': only [A-Za-z0-9_.-] characters are allowed" ;;
esac
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

# 实例注册表 + flock 跨实例互斥
# 目录优先级：/run/grape/worker-instances（root，跨用户）→ $TMPDIR/grape-worker-instances-<uid>
#             → $INSTALL_DIR/data/worker-instances（降级，仅同目录自洽，显式告警）
# 登记为 key=value 行（worker 主机不保证有 jq）。
REGISTRY_DIR="${GRAPE_WORKER_REGISTRY_DIR:-}"
REGISTRY_LOCK="${GRAPE_WORKER_REGISTRY_LOCK:-}"
_registry_paths() {
  if [ -n "$REGISTRY_DIR" ] && [ -n "$REGISTRY_LOCK" ]; then
    mkdir -p "$REGISTRY_DIR" 2>/dev/null || true
    return 0
  fi
  if mkdir -p /run/grape/worker-instances 2>/dev/null && : >> /run/grape/worker-registry.lock 2>/dev/null; then
    REGISTRY_DIR="/run/grape/worker-instances"
    REGISTRY_LOCK="/run/grape/worker-registry.lock"
    return 0
  fi
  _uid="$(id -u)"
  if mkdir -p "${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp}}/grape-worker-instances-$_uid" 2>/dev/null; then
    REGISTRY_DIR="${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp}}/grape-worker-instances-$_uid"
    REGISTRY_LOCK="${REGISTRY_DIR%/}/../grape-worker-registry-$_uid.lock"
    chmod 700 "$REGISTRY_DIR" 2>/dev/null || true
    : >> "$REGISTRY_LOCK" 2>/dev/null || true
    return 0
  fi
  REGISTRY_DIR="$INSTALL_DIR/data/worker-instances"
  REGISTRY_LOCK="$INSTALL_DIR/data/worker-registry.lock"
  mkdir -p "$REGISTRY_DIR" 2>/dev/null || true
  : >> "$REGISTRY_LOCK" 2>/dev/null || true
  log "Warning: no shared registry dir writable, instance registry falls back to $REGISTRY_DIR (cross-instance exclusion is weaker)"
}
_registry_acquire() {
  _registry_paths
  # 重定向失败时 `exec` 会终止非交互 shell，故先探测可写；且不要在此 `2>/dev/null`
  # （那会永久静音后续所有错误输出，包括 fail 的提示）。
  if ( : >>"$REGISTRY_LOCK" ) 2>/dev/null; then
    exec 9>>"$REGISTRY_LOCK"
    _REGISTRY_LOCK_OPEN=1
    flock -w 15 9 2>/dev/null || log "Warning: could not lock $REGISTRY_LOCK within 15s, continuing"
    _registry_prune
  else
    _REGISTRY_LOCK_OPEN=0
    log "Warning: registry lock not writable ($REGISTRY_LOCK), continuing without cross-instance lock"
  fi
}
_registry_release() {
  if [ "${_REGISTRY_LOCK_OPEN:-0}" = "1" ] && [ -e "/proc/self/fd/9" ]; then
    flock -u 9 2>/dev/null || true
    exec 9>&-
  fi
  _REGISTRY_LOCK_OPEN=0
}
_reg_field() { sed -n "s/^$2=//p" "$1" 2>/dev/null | head -1; }
_reg_pid_alive() { [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null; }
# 陈旧登记自愈：仅清理 PID 已不存在的登记（残留进程仍由 venv 前缀兜底匹配）
_registry_prune() {
  for _f in "$REGISTRY_DIR"/*.registry; do
    [ -f "$_f" ] || continue
    _p="$(_reg_field "$_f" pid)"
    if ! _reg_pid_alive "$_p"; then
      rm -f "$_f" 2>/dev/null || true
    fi
  done
}
# 冲突校验：同机其他安装目录已登记同一 unit → fail-fast（不动它的进程/unit）
registry_guard() {
  _registry_acquire
  _conflict=""
  for _f in "$REGISTRY_DIR"/*.registry; do
    [ -f "$_f" ] || continue
    _dir="$(_reg_field "$_f" install_dir)"
    [ "$_dir" = "$INSTALL_DIR" ] && continue      # 本实例（同目录重装）
    _unit="$(_reg_field "$_f" unit)"
    if [ -n "$_unit" ] && [ "$_unit" = "$SERVICE_NAME" ]; then
      _conflict="$_f"
      break
    fi
  done
  if [ -n "$_conflict" ]; then
    log "!!! Live worker instance already owns this identity: $(tr '\n' ' ' < "$_conflict")"
    log "!!! Refusing to stop/restart it. Use --service-name or a different --dir for a second worker."
    _registry_release
    fail "Instance conflict: unit $SERVICE_NAME belongs to install dir $(_reg_field "$_conflict" install_dir)"
  fi
  _registry_release
  return 0
}
registry_register() {
  _registry_acquire
  mkdir -p "$REGISTRY_DIR" 2>/dev/null || true
  cat > "$REGISTRY_DIR/${CRED_TYPE}-${WORKER_INSTANCE_KEY}.registry" <<EOF
unit=$SERVICE_NAME
install_dir=$INSTALL_DIR
module=$WORKER_MODULE
cred_type=$CRED_TYPE
pid=${1:-}
updated_at=$(date +%s)
EOF
  _registry_release
}
registry_clear() {
  _registry_paths
  rm -f "$REGISTRY_DIR/${CRED_TYPE}-${WORKER_INSTANCE_KEY}.registry" 2>/dev/null || true
}

# systemd 可用性检测：容器环境（如 DevSpace）PID 1 非 systemd，root 模式也必须回退 nohup
_has_systemd() {
  [ "$(ps -p 1 -o comm= 2>/dev/null | tr -d ' ')" = "systemd" ] && command -v systemctl >/dev/null 2>&1
}

# ===== 0.1 本实例进程限域停止（Issue #3418）=====
DAEMON_PIDFILE="$INSTALL_DIR/data/worker.pid"
AGENT_PIDFILE="$INSTALL_DIR/data/worker.agent.pid"

# PID 归属校验：cmdline 必须指向本实例 venv 解释器或本实例启动脚本
_pid_is_own() {
  _pid="${1:-}"
  [ -n "$_pid" ] && [ -r "/proc/$_pid/cmdline" ] || return 1
  _cmdline="$(tr '\0' ' ' < "/proc/$_pid/cmdline" 2>/dev/null || true)"
  case "$_cmdline" in
    "$VENV/bin/python"*) return 0 ;;
    "$VENV/bin/python3"*) return 0 ;;
    *"$START_SCRIPT"*) return 0 ;;
  esac
  return 1
}
_stop_pidfile() {
  _pf="${1:-}"
  [ -f "$_pf" ] || return 0
  _p="$(head -1 "$_pf" 2>/dev/null | tr -dc '0-9' || true)"
  if [ -n "$_p" ] && _pid_is_own "$_p"; then
    kill "$_p" 2>/dev/null || true
    _n=0
    while [ "$_n" -lt 10 ] && kill -0 "$_p" 2>/dev/null; do
      sleep 1
      _n=$((_n + 1))
    done
    if _pid_is_own "$_p"; then
      kill -9 "$_p" 2>/dev/null || true
    fi
  fi
  rm -f "$_pf" 2>/dev/null || true
}
# 按 ERE 模式停进程：跳过自身与父进程（脚本 cmdline 可能含被测路径字面量）
_kill_pids_matching() {
  _kpat="${1:-}"
  _ksig="${2:-TERM}"
  [ -n "$_kpat" ] || return 0
  for _kp in $(pgrep -f "$_kpat" 2>/dev/null || true); do
    [ "$_kp" = "$$" ] && continue
    [ "$_kp" = "$PPID" ] && continue
    kill "-$_ksig" "$_kp" 2>/dev/null || true
  done
}
# 按 PID 表杀本实例 agent：共享解释器的命中已按实例工作目录收窄，不能再交给模式匹配。
# 接收调用方快照，避免同一次 stop 里重复扫描与重算候选。
_kill_own_agent_pids() {
  local _ksig="${1:-TERM}" _kp
  shift || true
  for _kp in "$@"; do
    [ "$_kp" = "$$" ] && continue
    [ "$_kp" = "$PPID" ] && continue
    kill "-$_ksig" "$_kp" 2>/dev/null || true
  done
}
stop_own_worker() {
  log "Stopping this instance only (unit=${SERVICE_NAME}, dir=$INSTALL_DIR)"
  registry_clear
  # ① systemd：只停本实例 unit
  if [ "$ROOT_MODE" = "1" ] && _has_systemd && [ -f "$SERVICE_FILE" ]; then
    systemctl stop "$SERVICE_NAME" >/dev/null 2>&1 || true
    rm -f "$AGENT_PIDFILE" "$DAEMON_PIDFILE" 2>/dev/null || true
    sleep 1
  fi
  # ② PIDFile（cmdline 校验，跨实例天然隔离）
  _stop_pidfile "$AGENT_PIDFILE"
  _stop_pidfile "$DAEMON_PIDFILE"
  # ③ 兜底：本实例解释器命令行（venv 路径 + 真实 argv[0]）+ 模块右边界；
  #    共享解释器的命中已在 own_agent_pids 内按实例工作目录收窄。
  #    一次 PID 快照复用于 TERM/KILL 两轮，不在一次停止内重复 fork 解释器与全进程扫描。
  local _own_pids _still _kp
  _own_pids="$(own_agent_pids | tr '\n' ' ')"
  if [ -n "$_own_pids" ]; then
    _kill_own_agent_pids TERM $_own_pids
  fi
  _start_pat="$(regex_escape_path "$START_SCRIPT")"
  _kill_pids_matching "$_start_pat"
  if [ -n "$_own_pids" ]; then
    _still=""
    for _kp in $_own_pids; do
      if kill -0 "$_kp" 2>/dev/null; then _still="$_still $_kp"; fi
    done
    if [ -n "$_still" ]; then
      sleep 2
      _kill_own_agent_pids KILL $_still
    fi
  fi
  sleep 1
}
# 进程工作目录：共享解释器命中的限域判据。Linux 走 /proc；BSD/macOS 无 /proc，用 lsof
# 的 cwd 记录。三态：返回 0 并打印目录 = 已知；返回非 0 = 取不到（他用户进程 / 无 lsof /
# 目录已删除），调用方不得当作「非本实例」静默丢弃，须按「未知」留痕。
proc_cwd() {
  local _pid="${1:-}" _cwd=""
  [ -n "$_pid" ] || return 1
  if [ -L "/proc/$_pid/cwd" ]; then
    _cwd="$(readlink "/proc/$_pid/cwd" 2>/dev/null)" || return 1
    [ -n "$_cwd" ] || return 1
    printf '%s\n' "$_cwd"
    return 0
  fi
  _cwd="$(lsof -a -p "$_pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' || true)"
  [ -n "$_cwd" ] || return 1
  printf '%s\n' "$_cwd"
}
# 本实例存活的 agent 主进程 PID（限域判活）
# 实例目录内的解释器路径直接作判据；机器级共享解释器（macOS framework app bundle）同机
# 多实例共用同一个二进制，命中后必须再按进程工作目录收窄到 INSTALL_DIR——否则用同一
# framework Python 的另一实例 agent 会被认成本实例（判活假阳性，停进程时误杀他实例）。
# agent 全程在 INSTALL_DIR 下运行（start-worker.sh 的 cd、systemd 的 WorkingDirectory），
# 该目录因此可作实例判据。工作目录取不到时按「未知」跳过并留一次痕迹（不误杀他实例，
# 也不静默掩盖可能的漏判，见 #6503）。
own_agent_pids() {
  local _inside _shared _root _pid _cwd _unknown="" _mark
  [ -n "${_OWN_AGENT_PAT_LOADED:-}" ] || _own_agent_patterns_init
  _inside="${OWN_AGENT_INSIDE:-}"
  _shared="${OWN_AGENT_SHARED:-}"
  pgrep -f "${_inside}.*-m ${WORKER_MODULE_PAT}" 2>/dev/null || true
  [ -n "$_shared" ] || return 0
  _root="$(cd "$INSTALL_DIR" 2>/dev/null && pwd -P)" || _root="$INSTALL_DIR"
  for _pid in $(pgrep -f "${_shared}.*-m ${WORKER_MODULE_PAT}" 2>/dev/null || true); do
    if _cwd="$(proc_cwd "$_pid")"; then
      [ "$_cwd" = "$_root" ] || continue
      printf '%s\n' "$_pid"
    else
      _unknown="$_unknown $_pid"
    fi
  done
  if [ -n "$_unknown" ]; then
    _mark="${TMPDIR:-/tmp}/grape-own-cwd-unknown.$$"
    if [ ! -e "$_mark" ]; then
      : > "$_mark" 2>/dev/null || true
      log "Warning: cannot read working directory for shared-interpreter PID(s):$_unknown -- left unmatched as unknown; liveness may miss this instance's agent" >&2
    fi
  fi
}

# 目标机架构（Issue #515：worker 安装包按架构捆绑 python-x86_64/ python-aarch64/，
# 安装端按 uname -m 选对应目录；amd64/arm64 为兼容别称）
TARGET_ARCH="$(uname -m)"
case "$TARGET_ARCH" in
  x86_64|amd64) TARGET_ARCH="x86_64" ;;
  aarch64|arm64) TARGET_ARCH="aarch64" ;;
esac
# Issue #7358：浏览器缓存目录段按 canonical 架构命名（x86_64 -> x86-64，
# aarch64 不变），未知架构回退 unknown，与运行时 native_arch.cache_arch_tag 一致；
# Python 运行包仍按 TARGET_ARCH 选 python-<arch>/。
CACHE_ARCH_TAG="$TARGET_ARCH"
case "$TARGET_ARCH" in
  x86_64) CACHE_ARCH_TAG="x86-64" ;;
  aarch64) CACHE_ARCH_TAG="aarch64" ;;
  *) CACHE_ARCH_TAG="unknown" ;;
esac

log "Install dir: $INSTALL_DIR | Device: $DEVICE | Controller: $SERVER | Arch: $TARGET_ARCH | Mode: $([ "$ROOT_MODE" = 1 ] && echo root/systemd || echo user/nohup)"

# 优先级（bundled-first-2026-11-20）：包内自带解释器（python-<arch>/ 分目录，standalone
# 理由：包内 wheels 是按捆绑解释器版本打的（当前 cp312），优先用系统 Python 时
# ABI 对不上（3.11 装 cp312 轮子、3.14 装 cp312 轮子都失败），离线安装必回退在线。
# 包内解释器要等第 3 步解压后才可用，故此处只做系统探测留作兜底。
pick_python() {
  # Issue #7595：发现链 python3.x → python3 → python → Windows/MSYS py -3。
  for py in python3.13 python3.12 python3 python; do
    if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)' 2>/dev/null; then
      echo "$py"; return 0
    fi
  done
  if command -v py >/dev/null 2>&1; then
    _py_exe="$(py -3 -c 'import sys; print(sys.executable)' 2>/dev/null || true)"
    _py_exe="${_py_exe%$'\r'}"
    if [ -n "$_py_exe" ] && "$_py_exe" -c 'import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)' 2>/dev/null; then
      echo "$_py_exe"; return 0
    fi
  fi
  return 1
}
PY=""   # 留空：第 3.5 步先试包内捆绑解释器，失败才回落到系统 Python
_PY_SYSTEM="$(pick_python || true)"
if [ -z "$_PY_SYSTEM" ]; then
  log "No system Python>=3.12 found; bundled interpreter will be used (auto-detected after extraction)"
fi

# ===== 2. 下载运行包（公开端点，无需鉴权）=====
PKG_URL="$SERVER/api/runtime/grape-worker.tar.gz"
# Issue #7595：临时目录按 TMPDIR/TEMP/TMP/TASK_TMPDIR 取，避免写死 /tmp。
# 临时目录只交给 shell（mkdir/curl/gzip/tar/rm），一律 POSIX：MSYS/Cygwin 下
# TMPDIR/TEMP 常是原生 `C:\...` 形式，经 cygpath -u 转回（与 _guard_env.sh 同口径）。
_shell_path() {
  case "$(uname -s 2>/dev/null || true)" in
    *MINGW*|*MSYS*|*CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -u "$1" 2>/dev/null || printf '%s' "$1"; return 0; fi ;;
  esac
  printf '%s' "$1"
}
TMP_BASE="$(_shell_path "${TMPDIR:-${TEMP:-${TMP:-${TASK_TMPDIR:-/tmp}}}}")"
mkdir -p "$TMP_BASE" 2>/dev/null || TMP_BASE="$(mktemp -d 2>/dev/null || printf '%s' "${TMPDIR:-/tmp}")"
TMP_PKG="$TMP_BASE/grape-worker-$$.tar.gz"
log "Downloading worker package: $PKG_URL"
if ! curl -fsSL --connect-timeout 15 "$PKG_URL" -o "$TMP_PKG"; then
  rm -f "$TMP_PKG"
  fail "Failed to download worker package: $PKG_URL (check controller address / network reachability)"
fi
if ! gzip -t "$TMP_PKG" 2>/dev/null; then
  rm -f "$TMP_PKG"
  fail "Downloaded package corrupted (gzip check failed), please retry"
fi

# ===== 3. 解压到安装目录（幂等，升级前备份旧代码供回滚）=====
mkdir -p "$INSTALL_DIR"
# 升级回滚保护（2026-10-08）：覆盖代码前备份当前 src/ + VERSION。
# 第 6 步"杀旧起新"若新 agent 起不来，restore_upgrade_backup 可恢复旧版本重启，
# 避免 worker 永久失联（build-0005 / k8gtld1 两台实锤：杀旧成功、起新失败、
# 无人拉回）。备份只留最近一份（.upgrade-backup），旧备份先清，磁盘占用可控。
_upgrade_backup_dir="$INSTALL_DIR/.upgrade-backup"
if [ -d "$INSTALL_DIR/src" ]; then
  rm -rf "$_upgrade_backup_dir"
  mkdir -p "$_upgrade_backup_dir"
  cp -a "$INSTALL_DIR/src" "$_upgrade_backup_dir/src" 2>/dev/null || true
  [ -f "$INSTALL_DIR/VERSION" ] && cp -a "$INSTALL_DIR/VERSION" "$_upgrade_backup_dir/VERSION" 2>/dev/null || true
  log "Current code backed up to $_upgrade_backup_dir (auto-rollback on upgrade failure)"
fi
log "Extracting worker package to $INSTALL_DIR"
tar -xzf "$TMP_PKG" -C "$INSTALL_DIR" --strip-components=1 || fail "Failed to extract worker package"
# [配置目录实例化] 读侧（os_adapter.config_dir）以「安装根带 VERSION」作实例口径
# 判据之一：包缺 VERSION（手工拼树/异常包）时读侧会回落共享路径，与写侧
# $INSTALL_DIR/etc 分叉——显式告警让分叉可见，不静默。
if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ] && [ ! -f "$INSTALL_DIR/VERSION" ]; then
  log "Warning: $INSTALL_DIR has no VERSION after extraction; worker-side config_dir falls back to the shared path until VERSION is laid down"
fi

# ===== 3.1 清理遗留顶层模块目录（与 Windows install-worker.ps1 同口径）=====
# arch 分支把 src/runtime|agent|user|auth|observability 等顶层模块迁到
# src/domains|src/kernel；解压是覆盖式，旧目录残留会被 import 优先命中。
# 白名单制：src/ 下不在 canonical 清单内的目录一律删除。
if [ -f "$INSTALL_DIR/src/domains/runtime/engine/agent.py" ] && [ -d "$INSTALL_DIR/src" ]; then
  for _legacy_dir in "$INSTALL_DIR/src"/*; do
    [ -d "$_legacy_dir" ] || continue
    _legacy_name=$(basename "$_legacy_dir")
    case "$_legacy_name" in
      api|domains|kernel|runtime) continue ;;   # runtime = 包内 legacy 入口 shim
    esac
    rm -rf "$_legacy_dir" && log "Removed legacy module dir: src/$_legacy_name"
  done

  # src/runtime：旧版本真实模块（残留）与包内 shim 同名同路径。整体删掉后从包里
  # 重解三个 shim 文件；包内缺 shim 时保留现状，绝不把设备入口删空。
  _rt_dir="$INSTALL_DIR/src/runtime"
  if [ -d "$_rt_dir" ]; then
    _shim_stage=$(mktemp -d)
    _shim_ok=1
    for _shim in __init__.py agent.py cloud_worker.py; do
      tar -xzf "$TMP_PKG" -C "$_shim_stage" --strip-components=2 \
          "grape-worker/src/runtime/$_shim" 2>/dev/null || _shim_ok=0
    done
    if [ "$_shim_ok" = "1" ] && [ -f "$_shim_stage/runtime/agent.py" ]; then
      rm -rf "$_rt_dir"
      mkdir -p "$_rt_dir"
      cp -f "$_shim_stage"/runtime/* "$_rt_dir"/ 2>/dev/null || true
      log "Restored legacy entry shim: src/runtime (agent.py/cloud_worker.py)"
    else
      log "Warning: package has no complete src/runtime shim; kept existing dir as-is"
    fi
    rm -rf "$_shim_stage"
  fi
fi
rm -f "$TMP_PKG"

# ===== 3.5 升级前 import 冒烟检查（2026-10-14 五台 worker 心跳全断事故）=====
# 解压完成后、停旧进程之前，用目标 venv 实际 import 新代码。
# 拦截"包内缺模块/顶层 import 指向未打包模块"类坏包（当天事故：config.py 顶层
# import src.auth，但 src/auth/ 不在 MANIFEST → runtime-agent 启动即
# ModuleNotFoundError，systemd 5s 无限重启 6 小时，worker 永久失联）。
# 冒烟失败 → fail 并保留旧代码不动（第 6 步还没执行，旧进程仍在运行），
# worker 继续用旧版本心跳，等下一个修复版本——零中断。
# 注意：全新安装（无旧代码）时冒烟失败同样 fail，避免装出必死的实例。
# Issue #2923：自检覆盖 branch guard PR 查询依赖（vcs）与 lock 别名入口；
# 旧实现只 import config/agent，缺 src.vcs 的坏包仍能通过自检，运行期才在
# push 时抛 ModuleNotFoundError。这里逐模块 import，缺任一即判定坏包。
# 自检模块必须能在 worker 最小依赖（WORKER_DEPS，见第 4 节）下 import：自检在
# 建 venv + 安装依赖之后执行，此时 aiohttp/requests 等 worker 依赖已就绪。
# worker 不装 prometheus_client 等服务端专属依赖，若自检 import 了转发壳
# src.domains.insight.observability.otel（其父包会触发 GSB 指标注册），
# 依赖就绪的 worker venv 仍会 ModuleNotFoundError，导致全新安装/存量升级被误拒。
# 埋点请用零第三方依赖的 canonical 入口 src.kernel.otel。
_smoke_check() {
# venv 解释器兼容 POSIX (bin/python) 与 Windows (Scripts/python.exe) 两种布局：
# Git Bash/MSYS 下 Windows venv 没有 bin/python，自检不得因此被整段跳过（Issue #7819）。
# 内联探测：本函数会被单测整段抽取独立执行，不得依赖脚本顶层辅助函数。
_VPY=""
if [ -x "$VENV/bin/python" ]; then
  _VPY="$VENV/bin/python"
elif [ -x "$VENV/Scripts/python.exe" ]; then
  _VPY="$VENV/Scripts/python.exe"
fi
[ -x "$_VPY" ] || return 0   # 防御：venv 不可用时跳过（正常调用点已后移至建 venv + 装依赖之后，见第 4 节末尾）
  # Issue #2292（issue #2147 同根因）：pre-push 分支守卫在**钩子进程**里懒加载
  # src.kernel.lock / branch_guard，顶层 import agent 察觉不到缺这两个模块——
  # 坏包装上后所有 grape git push 都会 ImportError 被阻断（用户只能 --no-verify）。
  # 冒烟因此显式校验：canonical lock、存量别名 src.lock（老导入方）、新布局守卫。
  if _smoke_err="$("$_VPY" - "$INSTALL_DIR" 2>&1 <<'PY'
import importlib
import sys

install_dir = sys.argv[1]
sys.path.insert(0, install_dir)
modules = (
    "src.kernel.config",
    "src.kernel.lock",                       # branch_guard 租约依赖（Issue #2028）
    "src.lock",                              # 存量别名入口（老导入方，Issue #2292）
    "src.kernel.session_manager",
    "src.domains.runtime.engine.agent",
    "src.domains.runtime.engine.branch_guard",
    "src.domains.runtime.vcs.api_client",    # PR 查询依赖（Issue #2923）
    "src.kernel.otel",                       # worker 侧埋点依赖（零第三方依赖，canonical 入口）
    "src.api.deps",
    "src.api.auth_caps",
    "src.api.contracts_wiring",
    "opentelemetry.sdk",
    "lark_oapi",
)
missing = []
for name in modules:
    try:
        importlib.import_module(name)
    except Exception as exc:
        missing.append("%s (%s: %s)" % (name, exc.__class__.__name__, exc))
if not missing:
    try:
        _bg = importlib.import_module("src.domains.runtime.engine.branch_guard")
        _bg.assert_ancestor_relation_contract()
        _bg.assert_hook_template_version(
            _bg.render_pre_push_hook_content(install_dir, "contract-check"))
    except Exception as exc:
        missing.append("branch_guard hook contract (%s: %s)" % (exc.__class__.__name__, exc))
if missing:
    print("; ".join(missing))
    raise SystemExit(1)
PY
  )"; then
    log "New code import smoke check passed"
    _version_consistency_check
    return 0
  else
    # worker 侧埋点依赖 otel：缺包直接中止升级（架构守护 BLOCKED-1）。
    # 诊断 import 列表与主检查保持一致（否则报错指向无关模块）；otel 统一校验
    # canonical src/kernel/otel.py（域内 src.domains.insight.observability.otel
    # 只是转发薄壳，安装期不额外耦合 insight 域；src/observability 不存在，旧写法恒误报）。

    # Issue #2292：告警给出可执行修复动作，而不是只留裸栈让运维/Agent 猜。
    log "!!! New code import smoke check failed: $_smoke_err"
    log "!!! Upgrade rejected (old code untouched, worker keeps running the current version) -- please report this log to the controller maintainer"
    log "!!! Fix: the downloaded package is incomplete (missing src/kernel/lock.py, src/domains/runtime/engine/branch_guard.py, src/kernel/otel.py, src/api/deps.py, src/api/auth_caps.py) or the worker venv is missing a required capability package (opentelemetry.sdk, lark_oapi). Re-run install-worker.sh to fetch a rebuilt package, verify the pip mirror carries the missing packages, and report the missing module above to the controller maintainer."
    return 1
  fi
}

# Issue #2923：校验安装包 VERSION 与解压后 src/ 运行时指纹一致，
# 提前发现"安装包与运行时代码不一致"（缺模块/半旧包）导致的隐性降级。
_version_consistency_check() {
  [ -f "$INSTALL_DIR/VERSION" ] || return 0
  _vpy=""
  if [ -x "$VENV/bin/python" ]; then
    _vpy="$VENV/bin/python"
  elif [ -x "$VENV/Scripts/python.exe" ]; then
    _vpy="$VENV/Scripts/python.exe"
  fi
  [ -x "$_vpy" ] || return 0
  _pkg_ver="$(cat "$INSTALL_DIR/VERSION" 2>/dev/null || true)"
  _rt_ver="$("$_vpy" - "$INSTALL_DIR" 2>/dev/null <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from src.kernel.worker_package import worker_code_version
print(worker_code_version())
PY
)" || _rt_ver=""
  if [ -z "$_pkg_ver" ] || [ -z "$_rt_ver" ]; then
    log "Warning: worker version consistency check skipped (version unavailable)"
  elif [ "$_pkg_ver" != "$_rt_ver" ]; then
    log "Warning: worker package VERSION ($_pkg_ver) != runtime src fingerprint ($_rt_ver); package may be stale or modified in place, please reinstall a fresh package (re-run install-worker.sh with the current package)"
  else
    log "Worker package and runtime src version match ($_pkg_ver)"
  fi
}

# ===== 3.6 启动路径自检（--self-check，2026-11-19 Windows 升级即离线事故）=====
# import 冒烟只覆盖 import 期；__main__ 块里的平台差异看不到。
# 事故：Windows worker 升级到 h-6678e67005b5，__main__ 里裸 os.geteuid()（Windows 无此
# 函数）→ AttributeError 秒退 → daemon 重试 10 次后退出 → 设备升级完就离线。
# 这里跑与真实启动相同的入口（--self-check 在 root 守卫之后立刻退出，不连服务端）：
# 失败则拒绝升级，旧进程仍在跑，零中断。
_runtime_mode_env_selfcheck() {
  [ "${CRED_TYPE:-}" = "sandbox" ] || return 0
  _rme_mode=""
  _rme_provider=""
  if [ -n "${ENV_FILE:-}" ] && [ -f "$ENV_FILE" ]; then
    _rme_mode="$(sed -n 's/^[[:space:]]*GRAPE_RUNTIME_MODE=//p' "$ENV_FILE" 2>/dev/null | tail -1 | tr -d "\"' \t\r")"
    _rme_provider="$(sed -n 's/^[[:space:]]*CLOUD_WORKER_PROVIDER=//p' "$ENV_FILE" 2>/dev/null | tail -1 | tr -d "\"' \t\r")"
  fi
  if [ -z "${_rme_mode:-}" ] && [ -z "${GRAPE_RUNTIME_MODE:-}" ]; then
    _rme_mode=""
  else
    _rme_mode="${_rme_mode:-${GRAPE_RUNTIME_MODE:-}}"
  fi
  if [ -z "${_rme_provider:-}" ] && [ -z "${CLOUD_WORKER_PROVIDER:-}" ]; then
    _rme_provider=""
  else
    _rme_provider="${_rme_provider:-${CLOUD_WORKER_PROVIDER:-}}"
  fi
  if [ -z "$_rme_mode" ] && [ -z "$_rme_provider" ]; then
    log "WARN: startup self-check: managed worker missing GRAPE_RUNTIME_MODE / CLOUD_WORKER_PROVIDER (provider-check falls back to local validation; not blocking)"
  fi
  return 0
}

_start_check() {
  _VPY=""
  if [ -x "$VENV/bin/python" ]; then
    _VPY="$VENV/bin/python"
  elif [ -x "$VENV/Scripts/python.exe" ]; then
    _VPY="$VENV/Scripts/python.exe"
  fi
  [ -x "$_VPY" ] || return 0   # venv 未建（首次安装）：由第 6 步启动验证兜底
  _runtime_mode_env_selfcheck
  ( cd "$INSTALL_DIR" && { if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE" >/dev/null 2>&1 || true; set +a; fi; "$_VPY" -m src.domains.runtime.engine.agent --self-check; } >/tmp/.grape-self-check.$$ 2>&1 )
  _sc_rc=$?
  if [ "$_sc_rc" -eq 0 ]; then
    log "New code startup self-check passed: $(tail -1 /tmp/.grape-self-check.$$ 2>/dev/null)"
    rm -f /tmp/.grape-self-check.$$
    return 0
  fi
  log "!!! New code startup self-check failed (exit $_sc_rc): $(tail -1 /tmp/.grape-self-check.$$ 2>/dev/null)"
  log "!!! Upgrade rejected (old code untouched, worker keeps running the current version)"
  rm -f /tmp/.grape-self-check.$$
  return 1
}
_start_check || fail "New worker code cannot start (startup self-check failed); upgrade aborted, old code untouched"

_schema_flag_truthy() {
  case "$(printf '%s' "${1:-}" | tr 'A-Z' 'a-z' | tr -d '[:space:]')" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

_db_schema_check() {
  _VPY=""
  if [ -x "$VENV/bin/python" ]; then
    _VPY="$VENV/bin/python"
  elif [ -x "$VENV/Scripts/python.exe" ]; then
    _VPY="$VENV/Scripts/python.exe"
  fi
  [ -x "$_VPY" ] || return 0
  _db_skip="${GRAPE_SKIP_DB_INIT:-}"
  if [ -f "$ENV_FILE" ]; then
    _env_skip="$(sed -n -e "s/^[[:space:]]*export[[:space:]]*GRAPE_SKIP_DB_INIT=//p" -e "s/^[[:space:]]*GRAPE_SKIP_DB_INIT=//p" "$ENV_FILE" 2>/dev/null | tail -1 | sed 's/#.*$//' | tr -d "\"' \t\r" || true)"
    [ -n "$_env_skip" ] && _db_skip="$_env_skip"
  fi
  if _schema_flag_truthy "$_db_skip"; then
    log "Database schema self-check skipped: GRAPE_SKIP_DB_INIT is set (no DDL executed)"
    return 0
  fi
  _db_rc=0
  _db_out="$( ( if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE" >/dev/null 2>&1 || true; set +a; fi; cd "$INSTALL_DIR" || exit 1; "$_VPY" -m src.domains.runtime.distributed_locks_schema --ensure ) 2>&1 )" || _db_rc=$?
  if [ "$_db_rc" -eq 0 ]; then
    log "Database schema self-check passed: $_db_out"
    return 0
  fi
  log "!!! Database schema self-check failed (exit $_db_rc): $_db_out"
  log "!!! Missing or drifted runtime tables distributed_locks / branch_guard_state; fix: reinstall/upgrade the worker package, or run: cd $INSTALL_DIR && $VENV/bin/python -m src.domains.runtime.distributed_locks_schema --ensure"
  return 1
}

_lock_store_check() {
  _VPY=""
  if [ -x "$VENV/bin/python" ]; then
    _VPY="$VENV/bin/python"
  elif [ -x "$VENV/Scripts/python.exe" ]; then
    _VPY="$VENV/Scripts/python.exe"
  fi
  [ -x "$_VPY" ] || return 0
  _ls_db="$(read_env_flag DEVOPS_DB_PATH "${ENV_FILE:-}" 2>/dev/null || true)"
  _ls_out="$(
    cd "$INSTALL_DIR" || exit 0
    export DEVOPS_DB_PATH="${_ls_db:-$INSTALL_DIR/data/sessions.db}"
    "$_VPY" - "$INSTALL_DIR" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from src.domains.runtime.engine.dependency_check import (
    ensure_lock_store_health, format_lock_store_diagnostic)
res = ensure_lock_store_health(attempt_repair=True)
status = res.get("status") or "unknown"
if res.get("ok") and status == "writable":
    print("health=ok status=writable path=%s backend=%s" % (
        res.get("lock_store_path") or "-",
        res.get("backend") or "-"))
else:
    print("health=warn status=%s %s" % (
        status, format_lock_store_diagnostic(res.get("diagnostic") or {})))
PY
  )" || _ls_out="health=warn status=unknown probe failed"
  case "$_ls_out" in
    health=ok\ status=writable*)
      log "Lock store health: ${_ls_out#health=ok }"
      ;;
    *)
      log "Warning: lock store health check did not report writable: $_ls_out"
      log "Warning: lock store recovery guidance: make the lock store path and its parent directory writable by the worker user (chown/chmod u+rw), remount writable or point DEVOPS_DB_PATH at a writable volume, then re-run install-worker.sh to restore branch guard lease/drift checks"
      ;;
  esac
  return 0
}

# restore_upgrade_backup <起服务方式>：恢复备份的旧代码并按传入方式重启 agent。
# systemd: restore_upgrade_backup systemd；nohup: restore_upgrade_backup nohup
rollback_reason_label() {
  case "${1:-start_failed}" in
    registration_timeout) printf 'registration timed out\n' ;;
    process_failed) printf 'process exited before registration\n' ;;
    *) printf 'failed to start\n' ;;
  esac
}

restore_upgrade_backup() {
  _mode="${1:-nohup}"
  _reason="${2:-start_failed}"
  log "!!! New agent $(rollback_reason_label "$_reason"), rolling back to pre-upgrade code and restarting the old agent !!!"
  if [ ! -d "$_upgrade_backup_dir/src" ]; then
    # [全新安装语义修复 2026-11-05] 实例 52 实测：全新安装无备份（本来就没有旧代码），
    # 此时报错"worker will stay offline"是错的——worker 根本不需要回滚，探测/注册
    # 都在正常跑。正确动作 = 不动它，直接确认状态返回成功。
    if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
      log "No pre-upgrade backup (fresh install) -- nothing to roll back; new agent is ACTIVE, leaving it alone"
      return 0
    fi
    log "Rollback failed: no backup ($_upgrade_backup_dir missing) and service is NOT active -- manual intervention needed: journalctl -u $SERVICE_NAME"
    return 1
  fi
  rm -rf "$INSTALL_DIR/src"
  cp -a "$_upgrade_backup_dir/src" "$INSTALL_DIR/src"
  [ -f "$_upgrade_backup_dir/VERSION" ] && cp -a "$_upgrade_backup_dir/VERSION" "$INSTALL_DIR/VERSION"
  log "Restored old code ($(cat "$INSTALL_DIR/VERSION" 2>/dev/null || echo unknown))"
  if [ "$_mode" = "systemd" ]; then
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl restart "$SERVICE_NAME" >/dev/null 2>&1 || true
    if [ -n "${SERVICE_NAME:-}" ]; then
      _rb_pid="$(systemctl show "$SERVICE_NAME" --property=MainPID --value 2>/dev/null || true)"
      if [ -n "$_rb_pid" ]; then registry_register "$_rb_pid"; fi
    fi
  else
    # 2026-10-08 follow-up：先杀残留的新进程再起旧版。注册超时路径（启动验证 30s
    # 未 registered）调用本函数时，新 agent 进程可能仍存活——若不限域停进程，
    # 旧版起成功后新旧两进程并存，残留新进程可能反向注册击穿回滚。
    # Issue #3418：限域到本实例（systemd unit / PIDFile / venv 前缀 + 模块右边界），
    # 不再按模块名正则扫同机其他安装目录的 worker。
    stop_own_worker
    # setsid 属 util-linux，macOS/BSD 没有：直接 `setsid nohup ...` 只会在 stderr 留
    # `setsid: command not found`，回滚等于没重启进程却继续判活并报「回滚后仍未运行」。
    # Issue #6503：缺失时走 nohup 兜底（与 start_background_detached 同一降级）。
    if command -v setsid >/dev/null 2>&1; then
      setsid nohup "$START_SCRIPT" >> "$INSTALL_DIR/data/worker.log" 2>&1 < /dev/null &
    else
      nohup bash "$START_SCRIPT" >> "$INSTALL_DIR/data/worker.log" 2>&1 < /dev/null &
    fi
    disown 2>/dev/null || true
  fi
  sleep 5
  _rollback_pids="$(own_agent_pids)"
  if [ -n "$_rollback_pids" ]; then
    registry_register "$(printf '%s' "$_rollback_pids" | head -1)"
    log "Rollback OK: old agent restored and running"
    return 0
  fi
  log "Agent still not running after rollback -- worker offline, manual intervention needed (log: $INSTALL_DIR/data/worker.log / journalctl -u $SERVICE_NAME)"
  return 1
}

# 日志水位：注册判据只认「本次启动之后」写入的行，历史运行留下的 registered 不算。
# 用 awk 的 NR（记录数）而不是 wc -l（换行数）：日志末行若没有结尾换行（上次运行被
# SIGKILL 截断写入的形态），wc -l 会少算一行，那一行历史注册行就会被 tail 重新纳入
# 扫描窗口 → 本次根本没注册也被判成功。文件不存在返回 0。
log_line_watermark() {
  local _f="${1:-}"
  if [ -n "$_f" ] && [ -f "$_f" ]; then
    awk 'END { printf "%d\n", NR }' "$_f" 2>/dev/null || printf '0\n'
  else
    printf '0\n'
  fi
}

log_registration_evidence() {
  printf '[install-worker] %s\n' "$*"
  printf '[install-worker] %s\n' "$*" >> "$INSTALL_DIR/data/registration-check.log" 2>/dev/null || true
  if command -v systemd-cat >/dev/null 2>&1; then
    printf '%s\n' "$*" | systemd-cat -t install-worker 2>/dev/null || true
  fi
}

# 判活：只认启动前 PID 快照里没有的新 PID（区分「本次新起的 worker」与「尚未退出的旧实例」）。
# 用法：wait_new_agent_alive "<pids_before>"；命中时 stdout 打印新 PID。
# 限域判据内置在 own_agent_pids（含共享解释器命中的实例工作目录收窄），不接收外部模式。
wait_new_agent_alive() {
  local _before="${1:- }"
  local _max="${_AGENT_START_POLL_MAX:-15}" _gap="${_AGENT_START_POLL_INTERVAL:-1}"
  local _alive="" _p _i
  for _i in $(seq 1 "$_max"); do
    for _p in $(own_agent_pids); do
      case "$_before" in
        *" $_p "*) : ;;
        *) _alive="$_p" ;;
      esac
      [ -n "$_alive" ] && break
    done
    [ -n "$_alive" ] && break
    sleep "$_gap"
  done
  [ -n "$_alive" ] || return 1
  printf '%s\n' "$_alive"
}

# 注册判据：只看日志水位之后新写入的行（历史注册行不参与判定）。
# 用法：wait_runtime_registered "<log>" "<起始行号>" "<注册日志标记>" "<轮数>"；默认 10 × 3s。
REG_WAIT_BASE_SECONDS=60
REG_WAIT_PER_ENGINE_SECONDS=15
REG_WAIT_MIN_SECONDS=90
REG_WAIT_MAX_SECONDS=300
REG_WAIT_DEFAULT_ENGINES=7
REG_WAIT_SANDBOX_SECONDS=240

_engine_count_probe() {
  if ! command -v timeout >/dev/null 2>&1; then
    return 1
  fi
  (
    cd "$INSTALL_DIR" || exit 1
    env -u PYTHONPATH -u PYTHONHOME timeout 20 "$VENV/bin/python" -c '
from src.domains.runtime.public import discover_backends
from src.domains.runtime.agents.executor import local_discovery_bypass
with local_discovery_bypass():
    rows = discover_backends()
print(sum(1 for b in rows if b.get("installed")))
' 2>/dev/null
  )
}

local_engine_count() {
  local _n
  _n="$(_engine_count_probe 2>/dev/null || true)"
  case "$_n" in
    ''|*[!0-9]*) _n="$REG_WAIT_DEFAULT_ENGINES" ;;
  esac
  printf '%s\n' "$_n"
}

reg_elapsed_seconds() {
  printf '%s\n' "$(( $(date +%s) - ${1:-0} ))"
}

compute_reg_wait_seconds() {
  local _n="${1:-}" _s
  case "$_n" in
    ''|*[!0-9]*) _n="$REG_WAIT_DEFAULT_ENGINES" ;;
  esac
  _s=$((REG_WAIT_BASE_SECONDS + _n * REG_WAIT_PER_ENGINE_SECONDS))
  if [ "$_s" -lt "$REG_WAIT_MIN_SECONDS" ]; then
    _s="$REG_WAIT_MIN_SECONDS"
  fi
  if [ "$_s" -gt "$REG_WAIT_MAX_SECONDS" ]; then
    _s="$REG_WAIT_MAX_SECONDS"
  fi
  printf '%s\n' "$_s"
}

reg_wait_seconds() {
  if [ "${CRED_TYPE:-}" = "sandbox" ]; then
    printf '%s\n' "$REG_WAIT_SANDBOX_SECONDS"
    return 0
  fi
  compute_reg_wait_seconds "$(local_engine_count)"
}

wait_runtime_registered() {
  local _f="${1:-}" _from="${2:-1}" _mark="${3:-${REGISTER_LOG:-RuntimeAgent registered}}"
  local _loops="${4:-${_reg_timeout_loops:-10}}" _pid="${5:-}" _i
  for _i in $(seq 1 "$_loops"); do
    if [ $((_i % 10)) -eq 0 ]; then
      log "waiting for worker registration... ($((_i * 3))s elapsed)"
    fi
    if tail -n "+${_from}" "$_f" 2>/dev/null | grep -c "$_mark" >/dev/null; then
      return 0
    fi
    if [ -n "$_pid" ] && ! kill -0 "$_pid" 2>/dev/null; then
      return 2
    fi
    if tail -n "+${_from}" "$_f" 2>/dev/null | grep -cE "Traceback \(most recent call last\)|CRITICAL: Worker crashed" >/dev/null; then
      return 3
    fi
    sleep 3
  done
  return 1
}

# 校验包内 SHA256SUMS：包内路径带 grape-worker/ 前缀，解压 --strip-components=1 后
# 实际文件在安装目录根，校验时去掉前缀（存在则校验；缺失仅告警）
# 校验工具分平台（Issue #6503）：GNU coreutils 是 sha256sum，BSD/macOS 只有 shasum。
# 缺工具 ≠ 包被篡改，返回 2 让调用方告警「无从校验」而不是「校验不通过」。
_package_checksum() {
  if command -v sha256sum >/dev/null 2>&1; then
    ( cd "$INSTALL_DIR" && sed 's|  grape-worker/|  |' SHA256SUMS | sha256sum -c >/dev/null 2>&1 )
  elif command -v shasum >/dev/null 2>&1; then
    ( cd "$INSTALL_DIR" && sed 's|  grape-worker/|  |' SHA256SUMS | shasum -a 256 -c >/dev/null 2>&1 )
  else
    return 2
  fi
}
if [ -f "$INSTALL_DIR/SHA256SUMS" ]; then
  _cks_rc=0
  _package_checksum || _cks_rc=$?
  case "$_cks_rc" in
    0) log "Worker package content checksum verified (SHA256SUMS)" ;;
    2) log "Warning: neither sha256sum nor shasum on this host, package content unverified (install continues)" ;;
    *) log "Warning: package checksum mismatch, verify the source is trusted" ;;
  esac
fi
mkdir -p "$CFG_DIR"
if [ -f "$INSTALL_DIR/VERSION" ]; then
  cp "$INSTALL_DIR/VERSION" "$VERSION_FILE" 2>/dev/null || true
  log "Worker version: $(cat "$VERSION_FILE" 2>/dev/null || echo unknown)"
fi

# data/ 运行时目录
mkdir -p "$INSTALL_DIR/data"

# ===== 3.5 包内解释器补探测（解压后）+ 架构校验（Issue #515）=====
# 双保险：① 按 TARGET_ARCH 选 python-<arch>/ 目录（与包内捆绑目录对应）；
#         ② 试运行 --version 确认可执行（免解析 ELF，交叉架构/损坏包提前暴露）。
# （旧实现：x86_64 机选中 aarch64 解释器 → venv 创建时 Exec format error 直接退出）。
# 注：python/ 单目录为老主控旧包格式兜底（同样过 --version 校验，防交叉架构误选）。
_pick_bundled_python() {
  for _cand in "$INSTALL_DIR/python-$TARGET_ARCH/bin/python3" "$INSTALL_DIR/python/bin/python3"; do
    if [ -x "$_cand" ] && "$_cand" --version >/dev/null 2>&1; then
      echo "$_cand"
      return 0
    fi
  done
  return 1
}
if [ -z "$PY" ]; then
  _BUNDLED_PY="$(_pick_bundled_python || true)"
  if [ -n "$_BUNDLED_PY" ]; then
    PY="$_BUNDLED_PY"
    log "Using bundled Python (standalone, arch=$TARGET_ARCH, no system install needed)"
  else
    log "Warning: bundled Python for arch '$TARGET_ARCH' is missing or cannot run on this machine (arch mismatch or corrupted package)"
    log "Hint: install a system Python>=3.12 first (apt/yum install python3.12 python3.12-venv), then retry"
  fi
fi
if [ -z "$PY" ] && [ -n "$_PY_SYSTEM" ]; then
  PY="$_PY_SYSTEM"
  log "Warning: bundled Python unusable on this machine; falling back to system Python ($PY)." \
      "Offline wheels are built for the bundled interpreter version -- if dependency install fails, retry online or use a package matching this Python version"
fi
if [ -z "$PY" ]; then
  fail "Python>=3.12 not found; install a system Python>=3.12 first (apt/yum install python3.12 python3.12-venv) and retry, or re-download the install package from an upgraded controller (should contain python-$TARGET_ARCH/)"
fi
log "Using Python: $PY ($("$PY" --version 2>&1 | awk '{print $2}'))"

# ===== 4. 建 venv + 最小依赖 =====
# venv 三级自愈（Issue #257 B1）：pip 文件在但损坏（ModuleNotFoundError）时递进修复
#   Level 1: ensurepip --upgrade
#   Level 2: get-pip.py（curl 下载执行）
#   Level 3: 删除 .venv 重建（site-packages 损坏，pip+aiohttp 都丢）
_PY_MM="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
[ -n "$_PY_MM" ] || fail "Cannot determine selected Python version: $PY"
_realpath() { "$PY" -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1" 2>/dev/null || true; }
_venv_python_ok() {
  [ -x "$VENV/bin/python" ] || return 1
  _vp_mm="$("$VENV/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
  [ "$_vp_mm" = "$_PY_MM" ] || return 1
  [ -f "$VENV/pyvenv.cfg" ] || return 1
  _cfg_ver="$(awk -F= 'tolower($1) ~ /^[[:space:]]*version[[:space:]]*$/ {gsub(/[[:space:]]/,"",$2); split($2,a,"."); print a[1]"."a[2]; exit}' "$VENV/pyvenv.cfg" 2>/dev/null || true)"
  _cfg_ver_info="$(awk -F= 'tolower($1) ~ /^[[:space:]]*version_info[[:space:]]*$/ {gsub(/[[:space:]]/,"",$2); split($2,a,"."); print a[1]"."a[2]; exit}' "$VENV/pyvenv.cfg" 2>/dev/null || true)"
  if [ -n "$_cfg_ver" ] && [ "$_cfg_ver" != "$_PY_MM" ]; then return 1; fi
  if [ -n "$_cfg_ver_info" ] && [ "$_cfg_ver_info" != "$_PY_MM" ]; then return 1; fi
  if [ -z "$_cfg_ver" ] && [ -z "$_cfg_ver_info" ]; then return 1; fi
  [ -d "$VENV/lib/python$_PY_MM/site-packages" ] || [ -d "$VENV/lib64/python$_PY_MM/site-packages" ] || return 1
  return 0
}
_cleanup_stale_venv_trees() {
  _cur_ver="$1"
  if [ -z "$VENV" ] || [ -z "$_cur_ver" ]; then
    log "Warning: refusing stale venv tree cleanup with empty VENV or version"
    return 0
  fi
  _venv_real="$(_realpath "$VENV")"
  if [ -z "$_venv_real" ] || [ ! -d "$_venv_real" ]; then
    log "Warning: refusing stale venv tree cleanup, VENV path cannot be resolved: $VENV"
    return 0
  fi
  for _lib in "$VENV/lib" "$VENV/lib64"; do
    [ -d "$_lib" ] || continue
    _lib_real="$(_realpath "$_lib")"
    case "$_lib_real" in
      "$_venv_real"/lib|"$_venv_real"/lib64) ;;
      *) log "Warning: skipping stale tree scan, lib path outside venv: $_lib"; continue ;;
    esac
    for _tree in "$_lib"/python*; do
      [ -d "$_tree" ] || continue
      _base="$(basename "$_tree")"
      printf '%s' "$_base" | grep -Eq '^python[0-9]+\.[0-9]+$' || continue
      _tree_ver="${_base#python}"
      [ "$_tree_ver" != "$_cur_ver" ] || continue
      _tree_real="$(_realpath "$_tree")"
      if [ -z "$_tree_real" ] || [ "$_tree_real" != "$_lib_real/$_base" ]; then
        log "Warning: skipping stale tree outside boundary: $_tree -> ${_tree_real:-unresolved}"
        continue
      fi
      case "$_tree_real" in
        "$_venv_real"/*) ;;
        *) log "Warning: skipping stale tree outside venv: $_tree_real"; continue ;;
      esac
      log "Cleaning stale Python tree (python $_tree_ver != current $_cur_ver): $_tree_real"
      rm -rf -- "$_tree_real"
    done
  done
}
_remove_legacy_grape() {
  _cur_ver="$1"
  _sites=""
  for _lib in "$VENV/lib" "$VENV/lib64"; do
    _sp="$_lib/python$_cur_ver/site-packages"
    [ -d "$_sp" ] || continue
    _sites="$_sites $_sp"
  done
  [ -n "$_sites" ] || return 0
  _legacy_found=0
  for _sp in $_sites; do
    for _di in "$_sp"/*.dist-info; do
      [ -d "$_di" ] || continue
      _meta="$_di/METADATA"
      [ -f "$_meta" ] || continue
      _name="$(awk -F': *' 'tolower($1)=="name"{print $2; exit}' "$_meta" 2>/dev/null | tr -d '\r' | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]' || true)"
      if [ "$_name" = "grape" ]; then _legacy_found=1; fi
    done
  done
  if [ "$_legacy_found" = "1" ]; then
    log "Removing legacy grape distribution from $VENV"
    "$VENV/bin/python" -m pip uninstall -y grape >/dev/null 2>&1 || log "Warning: pip uninstall -y grape returned non-zero; cleaning confirmed legacy residual files"
  fi
  for _sp in $_sites; do
    for _di in "$_sp"/grape-*.dist-info; do
      [ -d "$_di" ] || continue
      _meta="$_di/METADATA"
      [ -f "$_meta" ] || continue
      _name="$(awk -F': *' 'tolower($1)=="name"{print $2; exit}' "$_meta" 2>/dev/null | tr -d '\r' | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]' || true)"
      [ "$_name" = "grape" ] || continue
      log "Cleaning legacy grape distribution metadata: $_di"
      rm -rf -- "$_di"
    done
    if [ -d "$_sp/grape" ]; then
      log "Cleaning legacy grape module tree: $_sp/grape"
      rm -rf -- "$_sp/grape"
    fi
  done
}
_venv_pip_ok() { "$VENV/bin/python" -m pip --version >/dev/null 2>&1; }

VENV_REUSED=0
if [ ! -x "$VENV/bin/python" ] || ! _venv_python_ok; then
  if [ -d "$VENV" ]; then
    log "Removing mismatched venv (interpreter/pyvenv.cfg/site-packages inconsistent with $PY $_PY_MM)"
  fi
  log "Creating venv ($PY)"
  rm -rf "$VENV"
  "$PY" -m venv "$VENV"
  _own_agent_patterns_reset
else
  VENV_REUSED=1
fi

# 确保 venv 内有 pip 且可用（文件存在 ≠ 可用——Issue #123 pip 损坏场景）
PIP_CMD="$VENV/bin/pip"
if [ -x "$PIP_CMD" ] && _venv_pip_ok; then
  : # pip 文件在且可正常 import，无需修复
elif [ -x "$VENV/bin/pip3" ] && "$VENV/bin/python" -m pip3 --version >/dev/null 2>&1; then
  log "venv has no pip (but has pip3), using pip3 instead"
  PIP_CMD="$VENV/bin/pip3"
else
  # pip 缺失或损坏——三级递进自愈
  log "venv pip not usable, starting 3-level self-repair..."
  # Level 1: ensurepip
  log "  [1/3] trying ensurepip --upgrade..."
  if "$VENV/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 && _venv_pip_ok; then
    log "  ensurepip repair succeeded"
  else
    # Level 2: get-pip.py
    log "  [2/3] ensurepip did not help, trying get-pip.py..."
    if curl -fsSL https://bootstrap.pypa.io/get-pip.py | "$VENV/bin/python" >/dev/null 2>&1 && _venv_pip_ok; then
      log "  get-pip.py repair succeeded"
    else
      # Level 3: 重建 venv
      log "  [3/3] pip badly broken (site-packages damaged), rebuilding venv..."
      _saved_ver=""
      [ -f "$VERSION_FILE" ] && _saved_ver=$(cat "$VERSION_FILE" 2>/dev/null || true)
      rm -rf "$VENV"
      "$PY" -m venv "$VENV"
      _own_agent_patterns_reset
      "$VENV/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 || \
        curl -fsSL https://bootstrap.pypa.io/get-pip.py | "$VENV/bin/python" >/dev/null 2>&1 || true
      [ -n "$_saved_ver" ] && echo "$_saved_ver" > "$VERSION_FILE" 2>/dev/null || true
      if _venv_pip_ok; then
        log "  venv rebuilt, pip restored"
      else
        fail "All 3 venv self-repair levels failed, pip still unusable. Manually remove $VENV and retry, or install the python3-venv package"
      fi
    fi
  fi
  # 统一 PIP_CMD（ensurepip/get-pip 可能只装 pip3）
  if [ ! -x "$PIP_CMD" ] && [ -x "$VENV/bin/pip3" ]; then
    PIP_CMD="$VENV/bin/pip3"
  fi
fi
if [ "$VENV_REUSED" = "1" ]; then
  _cleanup_stale_venv_trees "$_PY_MM"
  _remove_legacy_grape "$_PY_MM"
fi
# 候选表在本 shell 预热一次：生产调用点都在命令替换子 shell 里（$(own_agent_pids)），
# 子 shell 内的赋值回不到父 shell；若只在子 shell 内惰性初始化，每次判活都会重新
# fork 解释器自报。venv 与 pip 就绪后（含 venv 重建路径）在此显式初始化，子 shell
# 继承缓存标志与候选值。
_own_agent_patterns_init
# Issue #699 Phase 0: requirements-worker.txt merged into pyproject.toml [worker] extra.
# [沙箱迁移生效性修复 2026-11-10] 列表必须与 pyproject.toml [project.optional-dependencies]
# worker 保持一致（声明与消费同源）——此前 pyproject 加了 cubesandbox/requests/cryptography
# 但安装脚本硬列表没跟上 → 沙箱 worker 装机缺平台 SDK（skip template scan）与凭据加密
# （crypto 软降级告警），.17 实例 852b4efd 实证；二期 7506b5c6 靠手工 pip 补装掩盖。
# 2026-11-20：补 fastapi——pyproject [worker] 与 WORKER_DEPS 早已声明，脚本硬列表
# 没跟上，Windows 装机后任务链路 `stream failed: No module named 'fastapi'`
# （`src.domains.mgmt.public` 的历史导入面）。三处清单必须同源。
# Issue #2092：补 pymysql——src/kernel/mysql_compat.py 模块级 import 且随包下发；
# 任务路径再经 mgmt public 面连主控域库（platform_card/git write context/skill
# scope resolve），装包 worker 缺它 → 任务流 `stream failed: No module named 'pymysql'`。
# [devbox-sdk 12-03] 与 worker_package.WORKER_DEPS 同步：src 已含 devbox 后端，
# 缺 SDK 时模板扫描静默跳过（"platform 'devbox' SDK not installed"）→ 引擎
# 永远注册不上（离线包装了 wheel 但这份 bash 清单漏了它，实测 venv 仍缺——
# 两份清单须同步改）。wheel 已在离线包 wheels/（py3-none-any 全平台通用）。
WORKER_DEPS="aiohttp bcrypt click httpx cubesandbox devbox-sdk requests cryptography fastapi pyyaml zstandard pymysql dbutils prometheus-client psutil ruff pytest pytest-asyncio pytest-timeout sqlalchemy opentelemetry-sdk opentelemetry-exporter-otlp-proto-http lark-oapi"
if [ -f "$INSTALL_DIR/pyproject.toml" ]; then
  # pip 镜像：默认清华（国内网络 pypi.org 直连常超时），可用 PIP_INDEX_URL 或 --pip-index 覆盖
  PIP_INDEX="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
  # 优先离线安装：包内已带依赖 wheels（grape-worker/wheels/），免网络下载
  if [ -d "$INSTALL_DIR/wheels" ] && ls "$INSTALL_DIR/wheels"/*.whl >/dev/null 2>&1; then
    log "Installing deps offline (bundled wheels: $(ls "$INSTALL_DIR/wheels"/*.whl | wc -l) files, no network needed)"
    if "$PIP_CMD" install --quiet --no-index --find-links "$INSTALL_DIR/wheels" \
        $WORKER_DEPS; then
      log "Deps installed offline (wheels auto-matched to arch $TARGET_ARCH by pip)"
    else
      log "Offline install failed (platform wheel not bundled or python version mismatch), falling back to online..."
      if ! "$PIP_CMD" install --quiet -i "$PIP_INDEX" --retries 3 --timeout 30 \
          $WORKER_DEPS; then
        log "Dependency install failed. Check network and retry, or specify a reachable mirror:"
        log "  PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple bash -c 'curl -fsSL $SERVER/api/runtime/install | bash -s -- --token <token> --server $SERVER'"
        fail "Dependency install failed (worker cannot start without aiohttp): retry this install command, or set PIP_INDEX_URL to a reachable pip mirror"
      fi
    fi
  else
    log "Installing deps online (mirror: $PIP_INDEX, first run takes minutes)"
    if ! "$PIP_CMD" install --quiet -i "$PIP_INDEX" --retries 3 --timeout 30 \
        $WORKER_DEPS; then
      fail "Dependency install failed (worker cannot start without aiohttp): retry this install command, or set PIP_INDEX_URL to a reachable pip mirror"
    fi
    # 安装完成打印实际版本(pip list 里的 worker 依赖)
    log "Installed dependency versions:"
    "$PIP_CMD" list --format=freeze 2>/dev/null | grep -iE '^(aiohttp|bcrypt|click|httpx|cubesandbox|requests|cryptography|fastapi|grape)==?' | sed 's/^/    /' || true
  fi
fi

# Issue #2923：自检放在建 venv + 安装依赖之后，覆盖全新安装与升级两条路径。
# 旧实现调用点在 venv 创建之前，首次安装因 `[ -x "$VENV/bin/python" ]` 直接跳过，
# 装出缺模块的坏包仍会成功（AC4 仅覆盖升级）。此时尚未停旧进程，失败可安全中止。
_smoke_check || fail "New worker package import smoke check failed (bad package); install/upgrade aborted, old code untouched"

# ===== 4.5 安装 grape CLI（独立项目 grape-cli；优先随包离线 wheel，失败回退在线）=====
GRAPE_CLI_MIN_VERSION="0.3.4"
GRAPE_CLI_PROBE_TIMEOUT_S="${GRAPE_CLI_PROBE_TIMEOUT_S:-10}"
_verify_grape_cli_deploy_gate() {
  _gate_bin="$VENV/bin/grape"
  if [ ! -x "$_gate_bin" ]; then
    log "Warning: no '$_gate_bin' installed; deploy gate $GRAPE_CLI_MIN_VERSION not verified (worker keeps running)."
    return 0
  fi
  _gate_out="$("$_gate_bin" --version 2>/dev/null || true)"
  _gate_line="$(printf '%s\n' "$_gate_out" | awk 'NF { line = $0 } END { if (line != "") print line }')"
  _gate_actual="$(printf '%s' "$_gate_line" | grep -oE '[0-9]+(\.[0-9]+)*' | head -n 1 || true)"
  if [ -z "$_gate_actual" ]; then
    log "Warning: installed grape CLI version is unparsable (${_gate_line}); deploy gate $GRAPE_CLI_MIN_VERSION not verified (worker keeps running)."
    return 0
  fi
  if awk -v have="$_gate_actual" -v want="$GRAPE_CLI_MIN_VERSION" 'BEGIN {
        n = split(have, a, "."); m = split(want, b, ".")
        k = (n > m ? n : m)
        for (i = 1; i <= k; i++) {
          av = (i <= n ? a[i] + 0 : 0); bv = (i <= m ? b[i] + 0 : 0)
          if (av < bv) exit 1
          if (av > bv) exit 0
        }
        exit 0
      }'; then
    log "grape CLI deploy gate verified: ${_gate_actual} >= $GRAPE_CLI_MIN_VERSION"
  else
    fail "grape CLI ${_gate_actual} is below deploy gate $GRAPE_CLI_MIN_VERSION (missing GRAPE_AUTH_FILE fallback); upgrade: pip install --upgrade git+https://gitcode.com/grape-dev/grape-cli.git (or rebuild the worker package so wheels/ carries a newer grape_cli wheel), then re-run install-worker.sh"
  fi
}
_grape_wheel_pick() {
  "$VENV/bin/python" - "$GRAPE_CLI_MIN_VERSION" "$@" <<'PY'
import re, sys

floor = tuple(int(p) for p in sys.argv[1].split("."))


def key(ver, width):
    return ver + (0,) * (width - len(ver))


best = None
best_key = ()
for path in sys.argv[2:]:
    name = path.rsplit("/", 1)[-1]
    legacy = re.match(r"^grape-(\d+(?:\.\d+)*)-", name, re.I)
    if legacy:
        print("LEGACY\t" + name)
        continue
    m = re.match(r"^grape_cli-(\d+(?:\.\d+)*)-", name, re.I)
    if not m:
        print("UNPARSED\t" + name)
        continue
    ver = tuple(int(p) for p in m.group(1).split("."))
    width = max(len(ver), len(floor), len(best_key))
    if key(ver, width) < key(floor, width):
        print("BELOW\t" + name)
        continue
    if best is None or key(ver, width) > key(best_key, width):
        best, best_key = path, ver
if best:
    print("PICK\t" + best)
PY
}
_GRAPE_WHEEL=""
_grape_wheels=()
for _w in "$INSTALL_DIR"/wheels/grape*.whl; do
  [ -f "$_w" ] || continue
  _grape_wheels+=("$_w")
done
if [ ${#_grape_wheels[@]} -gt 0 ]; then
  while IFS=$'\t' read -r _kind _wpath; do
    [ -n "$_kind" ] || continue
    case "$_kind" in
      PICK)   _GRAPE_WHEEL="$_wpath" ;;
      LEGACY) log "WARN toolchain: bundled legacy grape wheel $_wpath 已拒绝（只接受发行名 grape_cli 的轮子）" ;;
      BELOW)  log "WARN toolchain: bundled grape wheel $_wpath 低于 $GRAPE_CLI_MIN_VERSION，拒绝离线装入" ;;
      *)      log "WARN toolchain: bundled wheel $_wpath 版本不可解析，跳过离线装入" ;;
    esac
  done <<< "$(_grape_wheel_pick "${_grape_wheels[@]}" 2>/dev/null)"
fi

_grape_cli_entry_venv() {
  local _bin="$1" _dir=""
  [ -n "$_bin" ] || return 1
  _dir="$(cd "$(dirname "$_bin")" 2>/dev/null && pwd)" || return 1
  _dir="$(cd "$_dir/.." 2>/dev/null && pwd)" || return 1
  printf '%s\n' "$_dir"
}
_grape_cli_version_probe() {
  local _bin="$1" _out="" _rc=0
  [ -n "$_bin" ] && [ -x "$_bin" ] || return 1
  if command -v timeout >/dev/null 2>&1; then
    _out="$(timeout "$GRAPE_CLI_PROBE_TIMEOUT_S" "$_bin" --version 2>&1)" || _rc=$?
  else
    _out="$("$_bin" --version 2>&1)" || _rc=$?
  fi
  case "$_out" in
    *"No module named 'grape_cli'"*|*'No module named "grape_cli"'*|*"No module named grape_cli"*) return 1 ;;
  esac
  [ "$_rc" -eq 0 ] || return 1
  printf '%s\n' "$_out"
  return 0
}
_grape_cli_module_ok() {
  local _venv="$1" _py=""
  [ -n "$_venv" ] || return 1
  _py="$_venv/bin/python"
  [ -x "$_py" ] || return 0
  (
    unset PYTHONHOME PYTHONPATH
    "$_py" -c 'import grape_cli' >/dev/null 2>&1
  )
}
_grape_cli_entry_ok() {
  local _bin="$1" _venv=""
  _grape_cli_version_probe "$_bin" >/dev/null 2>&1 || return 1
  _venv="$(_grape_cli_entry_venv "$_bin")" || return 1
  _grape_cli_module_ok "$_venv" || return 1
  return 0
}
_grape_cli_install_offline() {
  [ -n "${_GRAPE_WHEEL:-}" ] && [ -f "$_GRAPE_WHEEL" ] || return 1
  if "$PIP_CMD" install -q --no-index --find-links "$INSTALL_DIR/wheels" \
      "$_GRAPE_WHEEL" 2>/dev/null; then
    chmod +x "$VENV/bin/grape" 2>/dev/null || true
    log "grape CLI installed (offline wheel, bundled): $VENV/bin/grape"
    return 0
  fi
  return 1
}
_grape_cli_install_online() {
  if "$PIP_CMD" install -q --no-cache-dir \
      git+https://gitcode.com/grape-dev/grape-cli.git 2>/dev/null; then
    chmod +x "$VENV/bin/grape" 2>/dev/null || true
    log "grape CLI installed (online): $VENV/bin/grape"
    return 0
  fi
  log "Warning: grape-cli online install failed, no 'grape' inside agent yet; worker runs fine without it"
  return 1
}
if _grape_cli_install_offline; then
  :
else
  if [ -n "${_GRAPE_WHEEL:-}" ]; then
    log "Warning: offline grape wheel install failed, falling back to online..."
  fi
  _grape_cli_install_online || true
fi

# ===== 4.55 grape CLI 净化包装入口（Issue #4479 / 反馈 15527）=====
# pip console script 的 shebang 直接 exec venv 解释器，解释器初始化按 PYTHONHOME 找标准库：
# venv 是 python3.11、PYTHONHOME 指向 python3.12 运行时时加载错版本 re/_sre →
# `AssertionError: SRE module mismatch`（崩溃早于 CLI 用户代码，CLI 内部无法自愈）。
# 真实入口改名 grape-real，$VENV/bin/grape 换成先剥离 PYTHONHOME/PYTHONPATH 的 shell 包装，
# 使 agent shell 里任何 `grape ...` 都不受继承污染影响。
# 幂等：重复安装安全；pip 重装/升级覆盖了 grape 时（包装标记消失）重新按同一规则生成。
# #4479 wrapper begin
GRAPE_ENTRY="$VENV/bin/grape"
GRAPE_REAL_ENTRY="$VENV/bin/grape-real"
GRAPE_WRAPPER_MARK="grape-env-wrapper (Issue #4479)"
_install_grape_env_wrapper() {
  [ -f "$GRAPE_ENTRY" ] || return 0
  if grep -q "$GRAPE_WRAPPER_MARK" "$GRAPE_ENTRY" 2>/dev/null; then
    [ -x "$GRAPE_REAL_ENTRY" ] || { log "Warning: $GRAPE_REAL_ENTRY missing while wrapper present; reinstalling grape CLI entry"; return 1; }
    return 0
  fi
  _wrap_tmp="$GRAPE_ENTRY.tmp.$$"
  if ! cat > "$_wrap_tmp" <<EOF
#!/bin/sh
# $GRAPE_WRAPPER_MARK
# 执行前剥离 PYTHONHOME/PYTHONPATH：否则 venv 解释器会按外部 PYTHONHOME 加载异版本
# 标准库 re/_sre，启动即 AssertionError: SRE module mismatch（早于 grape 用户代码）。
unset PYTHONHOME PYTHONPATH
exec "$VENV/bin/python" "$GRAPE_REAL_ENTRY" "\$@"
EOF
  then
    rm -f "$_wrap_tmp" 2>/dev/null || true
    log "Warning: failed to write grape env wrapper temp file for $GRAPE_ENTRY"
    return 1
  fi
  chmod +x "$_wrap_tmp" 2>/dev/null || true
  if ! mv -f "$GRAPE_ENTRY" "$GRAPE_REAL_ENTRY"; then
    rm -f "$_wrap_tmp" 2>/dev/null || true
    log "Warning: failed to preserve original grape entry at $GRAPE_REAL_ENTRY"
    return 1
  fi
  if ! mv -f "$_wrap_tmp" "$GRAPE_ENTRY"; then
    mv -f "$GRAPE_REAL_ENTRY" "$GRAPE_ENTRY" 2>/dev/null || cp -f "$GRAPE_REAL_ENTRY" "$GRAPE_ENTRY" 2>/dev/null || true
    rm -f "$_wrap_tmp" 2>/dev/null || true
    log "Warning: failed to atomically replace grape env wrapper at $GRAPE_ENTRY; rolled back original entry"
    return 1
  fi
  log "grape CLI env wrapper installed: $GRAPE_ENTRY -> $GRAPE_REAL_ENTRY (strips PYTHONHOME/PYTHONPATH)"
  return 0
}
if ! _install_grape_env_wrapper; then
  log "Warning: grape CLI env wrapper unavailable; if the venv gets a foreign PYTHONHOME, grape will crash with SRE module mismatch (see #4479)"
fi
# #4479 wrapper end

_grape_cli_self_check() {
  local _entry="$VENV/bin/grape" _out=""
  if [ ! -e "$_entry" ]; then
    log "Warning: no '$_entry' installed; grape CLI self-check skipped (worker keeps running)."
    return 1
  fi
  if _grape_cli_entry_ok "$_entry"; then
    _out="$(_grape_cli_version_probe "$_entry" 2>/dev/null | head -n 1 || true)"
    log "grape CLI self-check passed: ${_out:-unknown}"
    return 0
  fi
  log "Warning: grape CLI self-check failed (entry/module mismatch) at $_entry; no auto-repair performed (worker keeps running without grape CLI)"
  return 1
}
_grape_cli_self_check || true
_verify_grape_cli_deploy_gate

# ===== 4.6 安装后 CLI smoke（#2789 P0-1，#4479 扩展）=====
# 显式带污染环境跑一次（脚本顶部 unset 只作用于本进程，不能证明污染下可用）：
# - PYTHONPATH=/app：容器基线污染（#2789）
# - PYTHONHOME=<异版本 python prefix>：本 Issue 根因，启动期 SRE module mismatch
# 失败仅告警，worker 主链路仍可用。
# #2789 CLI smoke begin
# 找一个标准库版本与 venv 解释器不同的 python prefix；找不到则只跑 PYTHONPATH 污染。
_mismatched_python_home() {
  _venv_ver="$("$VENV/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
  for _cand in /usr /usr/local /opt/python /opt/local; do
    for _std in "$_cand"/lib/python3.*; do
      [ -d "$_std" ] || continue
      _ver="$(basename "$_std" 2>/dev/null | sed 's/^python//')"
      [ -n "$_ver" ] || continue
      [ "$_ver" = "$_venv_ver" ] && continue
      printf '%s\n' "$_cand"
      return 0
    done
  done
  return 1
}
if [ -x "$VENV/bin/grape" ]; then
  _smoke_home="$(_mismatched_python_home || true)"
  if [ -n "$_smoke_home" ]; then
    if _cli_smoke_out="$(cd "$INSTALL_DIR" && PYTHONPATH=/app PYTHONHOME="$_smoke_home" "$VENV/bin/grape" --version 2>&1)"; then
      log "CLI smoke check passed (PYTHONPATH=/app PYTHONHOME=$_smoke_home): $_cli_smoke_out"
    else
      log "Warning: CLI smoke check failed (PYTHONPATH=/app PYTHONHOME=$_smoke_home): $_cli_smoke_out"
      log "Warning: verify '$VENV/bin/grape --version' after install; inherited PYTHONHOME/PYTHONPATH must not shadow the venv (see #4479 / #2790)"
    fi
  elif _cli_smoke_out="$(cd "$INSTALL_DIR" && PYTHONPATH=/app "$VENV/bin/grape" --version 2>&1)"; then
    log "CLI smoke check passed (PYTHONPATH=/app): $_cli_smoke_out"
  else
    log "Warning: CLI smoke check failed under PYTHONPATH=/app: $_cli_smoke_out"
    log "Warning: verify '$VENV/bin/grape --version' after install; an inherited PYTHONPATH must not shadow the venv (see #2790)"
  fi
fi
# #2789 CLI smoke end

# 能力校验（Issue #2227）：同一版本号也可能是不同构建（如离线 wheel 过旧缺 --sha），
# 因此探测实际 --help 而不是信任 `grape --version`。缺失时显式告警并记录实际版本，
# worker 仍继续运行（守卫退出码：scripts/check_grape_cli_drift.py；降级核验见
# help/api/10-git-repos.md「提交历史」）。
if [ -x "$VENV/bin/grape" ]; then
  _grape_version="$("$VENV/bin/grape" --version 2>/dev/null | head -1 || true)"
  _grape_commits_help="$("$VENV/bin/grape" git-repo commits --help 2>&1 || true)"
  case "$_grape_commits_help" in
    *--sha*)
      log "grape CLI capability verified: git-repo commits --sha available (version: ${_grape_version:-unknown})" ;;
    *)
      log "Warning: grape CLI lacks 'git-repo commits --sha' (version: ${_grape_version:-unknown}); branch/SHA commit verification is unavailable on this worker. Upgrade grape-cli, or use the fallback in help/api/10-git-repos.md (pulls get / contents --ref + local git log)." ;;
  esac
else
  log "Warning: no 'grape' CLI installed in $VENV/bin; 'git-repo commits --sha' is unavailable on this worker (worker keeps running)."
fi

VENV_ENTRY_DOCTOR_TIMEOUT="${GRAPE_VENV_ENTRY_DOCTOR_TIMEOUT:-30}"

_verify_grape_venv_entry() {
  _doc_bin="$VENV/bin/grape"
  if [ ! -x "$_doc_bin" ]; then
    log "Warning: grape CLI not executable at $_doc_bin; skipping venv-entry doctor self-check"
    return 0
  fi
  _doc_file="$(mktemp "${TMPDIR:-/tmp}/grape-doctor-venv-entry.XXXXXX" 2>/dev/null || true)"
  if [ -z "$_doc_file" ]; then
    log "Warning: cannot create temp file for doctor self-check; skipping venv-entry verification"
    return 0
  fi
  _doc_rc=0
  ( cd "$INSTALL_DIR" && env -u PYTHONHOME -u PYTHONPATH PATH="$VENV/bin:$PATH" timeout "$VENV_ENTRY_DOCTOR_TIMEOUT" "$_doc_bin" doctor --json-out >"$_doc_file" 2>/dev/null ) || _doc_rc=$?
  _doc_parsed="$(env -u PYTHONHOME -u PYTHONPATH "$VENV/bin/python" - "$_doc_file" <<'PY' 2>/dev/null || true
import json, sys
try:
    obj = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("NONE")
    sys.exit(0)
data = obj.get("data") if isinstance(obj, dict) else None
if not isinstance(data, list):
    print("NONE")
    sys.exit(0)
entry = next((x for x in data if isinstance(x, dict) and x.get("name") == "venv-entry"), None)
if entry is None:
    print("NONE")
    sys.exit(0)
print(str(entry.get("status", "")).replace("\n", " "))
print(str(entry.get("detail", "")).replace("\n", " "))
print(str(entry.get("hint", "")).replace("\n", " "))
PY
)"
  rm -f "$_doc_file" 2>/dev/null || true
  _doc_status="$(printf '%s\n' "$_doc_parsed" | sed -n '1p')"
  if [ -z "$_doc_status" ] || [ "$_doc_status" = "NONE" ]; then
    log "Warning: grape CLI doctor venv-entry check unavailable (rc=$_doc_rc); continuing without venv-entry verification"
    return 0
  fi
  _doc_detail="$(printf '%s\n' "$_doc_parsed" | sed -n '2p')"
  _doc_hint="$(printf '%s\n' "$_doc_parsed" | sed -n '3p')"
  if [ "$_doc_status" = "OK" ]; then
    log "grape doctor venv-entry OK: $_doc_detail"
    return 0
  fi
  fail "grape doctor venv-entry is $_doc_status: $_doc_detail${_doc_hint:+; hint: $_doc_hint}"
}
_verify_grape_venv_entry

# ===== 5. 写入接入配置（凭据 + 主系统地址，权限 600）=====
_MC_LEGACY_DEFAULT=20
_MC_MIN_CONCURRENT=2
_MC_BYTES_PER_SLOT_KB=1572864
_MC_MEMINFO="${_MC_MEMINFO:-/proc/meminfo}"
_MC_SOURCE_KEY=RUNTIME_MAX_CONCURRENT_SOURCE
_OLD_MAX_CONCURRENT=""
_OLD_MC_SOURCE=""
if [ -f "${ENV_FILE:-/nonexistent}" ]; then
  _OLD_MAX_CONCURRENT="$(grep -m1 '^RUNTIME_MAX_CONCURRENT_TASKS=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
  _OLD_MC_SOURCE="$(grep -m1 "^${_MC_SOURCE_KEY}=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
fi
_derive_max_concurrent() {
  _mc_env="$(printf '%s' "${RUNTIME_MAX_CONCURRENT_TASKS:-}" | tr -d '[:space:]')"
  _mc_old="$(printf '%s' "${_OLD_MAX_CONCURRENT:-}" | tr -d '[:space:]')"
  _mc_old_src="$(printf '%s' "${_OLD_MC_SOURCE:-}" | tr -d '[:space:]')"
  case "$_mc_env" in
    ''|*[!0-9]*) ;;
    *) if [ "$_mc_env" -ge 1 ] 2>/dev/null; then printf '%s explicit' "$_mc_env"; return 0; fi ;;
  esac
  case "$_mc_old" in
    ''|*[!0-9]*) ;;
    *)
      if [ "$_mc_old_src" = 'explicit' ] \
         || { [ -z "$_mc_old_src" ] && [ "$_mc_old" -ne "$_MC_LEGACY_DEFAULT" ]; }; then
        if [ "$_mc_old" -ge 1 ] 2>/dev/null; then printf '%s explicit' "$_mc_old"; return 0; fi
      fi
      ;;
  esac
  _mc_kb=""
  if [ -r "$_MC_MEMINFO" ]; then
    _mc_kb="$(awk '/^MemTotal:/ {print $2; exit}' "$_MC_MEMINFO" 2>/dev/null || true)"
  fi
  case "$_mc_kb" in
    ''|*[!0-9]*) printf '%s derived' "$_MC_LEGACY_DEFAULT"; return 0 ;;
  esac
  _mc_cpu=""
  if command -v nproc >/dev/null 2>&1; then
    _mc_cpu="$(nproc 2>/dev/null | tr -d '[:space:]')"
  fi
  if [ -z "$_mc_cpu" ] && [ -r /proc/cpuinfo ]; then
    _mc_cpu="$(grep -c '^processor' /proc/cpuinfo 2>/dev/null || true)"
  fi
  case "$_mc_cpu" in
    ''|*[!0-9]*) printf '%s derived' "$_MC_LEGACY_DEFAULT"; return 0 ;;
  esac
  _mc_mem=$(( _mc_kb / _MC_BYTES_PER_SLOT_KB ))
  _mc_cpu2=$(( _mc_cpu * 2 ))
  _mc_nproc=$_mc_cpu
  [ "$_mc_nproc" -gt "$_MC_LEGACY_DEFAULT" ] && _mc_nproc="$_MC_LEGACY_DEFAULT"
  [ "$_mc_nproc" -lt "$_MC_MIN_CONCURRENT" ] && _mc_nproc="$_MC_MIN_CONCURRENT"
  _mc="$_mc_mem"
  [ "$_mc_cpu2" -lt "$_mc" ] && _mc="$_mc_cpu2"
  [ "$_mc_nproc" -lt "$_mc" ] && _mc="$_mc_nproc"
  [ "$_mc" -gt "$_MC_LEGACY_DEFAULT" ] && _mc="$_MC_LEGACY_DEFAULT"
  [ "$_mc" -lt "$_MC_MIN_CONCURRENT" ] && _mc="$_MC_MIN_CONCURRENT"
  printf '%s derived' "$_mc"
}
_MC_RESOLVED="$(_derive_max_concurrent)"
MAX_CONCURRENT_TASKS="${_MC_RESOLVED%% *}"
MAX_CONCURRENT_SOURCE="${_MC_RESOLVED#* }"
if [ "$MAX_CONCURRENT_SOURCE" = 'derived' ] && [ -n "$_OLD_MAX_CONCURRENT" ] \
   && [ "$_OLD_MAX_CONCURRENT" != "$MAX_CONCURRENT_TASKS" ]; then
  log "Issue #4515: runtime.env max concurrent $_OLD_MAX_CONCURRENT -> $MAX_CONCURRENT_TASKS (derived from host MemTotal; export RUNTIME_MAX_CONCURRENT_TASKS before install to pin a value)"
fi
# 保留旧文件中「非本脚本管理」的所有行（重装/自动升级不应覆盖本地配置）：
# ① 读出旧文件中除 6 个 RUNTIME_* 受管键之外的键值行 ② cat 覆盖受管键 ③ 追加回保留行
# 事故（2026-11-10）：旧逻辑只保留 ^HERMES_CUSTOM，worker 自动升级后
# OPENGW_API_KEY（aishell-dsh 第三方模型）被抹掉 → 任务报
#   llm-pi-ai: no credential for provider route "opengw"
umask 077
_PRESERVED_KEYS=""
# 受管键清单（受管块整段重写；未带入键告警用全表）。
_MANAGED_KEYS_RE='^(RUNTIME_TOKEN|RUNTIME_SERVER_URL|RUNTIME_DEVICE_NAME|RUNTIME_MAX_CONCURRENT_TASKS|RUNTIME_MAX_CONCURRENT_SOURCE|RUNTIME_POLL_INTERVAL|RUNTIME_HEARTBEAT_INTERVAL|GRAPE_RUNTIME_MODE|CLOUD_WORKER_PROVIDER|CLOUD_WORKER_SERVER_URL|CLOUD_WORKER_TOKEN|CLOUD_WORKER_DEVICE_NAME|CLOUD_WORKER_POLL_INTERVAL|CLOUD_WORKER_HEARTBEAT_INTERVAL|CLOUD_WORKER_CREDENTIAL_ID|CLOUD_WORKER_CREDENTIAL_UID|GRAPESANDBOX_DISABLED_PLATFORMS|GRAPE_ALLOW_ROOT_ENGINE|GRAPE_WORKER_CONFIG_DIR|GRAPE_WORKER_SERVICE_UNIT_NAME|PUPPETEER_CACHE_DIR|PLAYWRIGHT_BROWSERS_PATH)='
# [配置目录实例化] 不做共享→实例的迁移（错误配置也会被
# 带过来）；保证的是「重写不丢键」：非受管键由下方 _PRESERVED_KEYS 从实例
# ENV_FILE 保留（实例文件在=升级/重装场景，键在文件里），全新首装（实例文件
# 不存在）本就无键可保，直接写新文件。
# 配套告警：自定义 --dir 实例首落 <install>/etc 时，若旧共享 runtime.env 里
# 还有非受管键（OPENGW_API_KEY / HERMES_CUSTOM_* 等运维手写项），它们不会被
# 自动带入——安装日志显式列出未带入键名，运维确认后手工并入（显式不静默）。
if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ] && [ ! -f "$ENV_FILE" ]; then
  if [ "$ROOT_MODE" = "1" ]; then _OLD_ENV="/etc/grape/runtime.env"; else _OLD_ENV="$HOME/.grape/runtime.env"; fi
  if [ -f "$_OLD_ENV" ]; then
    _NOT_CARRIED=$(grep -vE "$_MANAGED_KEYS_RE" "$_OLD_ENV" 2>/dev/null | grep -vE '^[[:space:]]*(#|$)' | grep -oE '^[A-Za-z_][A-Za-z0-9_]*' | sort -u | tr '\n' ' ' || true)
    if [ -n "$_NOT_CARRIED" ]; then
      log "WARN: shared runtime.env ($_OLD_ENV) has non-managed keys NOT carried into the instance config: $_NOT_CARRIED-- copy them manually into $ENV_FILE if still needed (first switch does not migrate)"
    fi
  fi
fi
# root 放行键的旧值快照（受管块截断重写前取——放行块 grep 新文件恒不命中，
# 会无条件写 =1 翻转运维手写的 0；有旧值则原样重写，无值才默认放行）。
# 非 root 形态同样取（F2：非 root 不重写该键，快照用于下方「未重写自管键保留」）。
_PREV_ALLOW_ROOT=""
if [ -f "$ENV_FILE" ]; then
  _PREV_ALLOW_ROOT="$(grep -m1 '^GRAPE_ALLOW_ROOT_ENGINE=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
fi
# 平台下架开关旧值快照（F2：非 sandbox 安装不重写该键，旧值显式补回防静默丢失；
# sandbox 形态的平台自证清空覆盖它）。
_PREV_DISABLED_PLATFORMS=""
if [ -f "$ENV_FILE" ]; then
  _PREV_DISABLED_PLATFORMS="$(grep -m1 '^GRAPESANDBOX_DISABLED_PLATFORMS=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
fi
if [ -f "$ENV_FILE" ]; then
  # 受管键=脚本重写的键 + 脚本自管键（GRAPESANDBOX_DISABLED_PLATFORMS 的平台
  # 自证清空、GRAPE_ALLOW_ROOT_ENGINE 的 root 放行、配置目录事实键）——自管键
  # 不得从旧文件保留（受管块会清空自管键，旧值保留会反向覆盖），见下方受管块重写。
    _PRESERVED_KEYS=$(grep -vE "$_MANAGED_KEYS_RE" "$ENV_FILE" 2>/dev/null | grep -vE '^[[:space:]]*(#|$)' | grep -vE '^[[:space:]]*(export[[:space:]]+)?JWT_SECRET=' || true)
fi
if [ "$CRED_TYPE" = "sandbox" ]; then
  # [沙箱迁移] 沙箱 worker：cloud_worker 配置（rta_ token 直用 Bearer 鉴权；
  # platform 决定 Provider 适配器；引擎注册从服务端模板拉取）
  cat > "$ENV_FILE" <<EOF
GRAPE_RUNTIME_MODE=cloud_worker
CLOUD_WORKER_PROVIDER=$PLATFORM
CLOUD_WORKER_SERVER_URL=$SERVER
CLOUD_WORKER_TOKEN=$TOKEN
CLOUD_WORKER_DEVICE_NAME=$DEVICE
CLOUD_WORKER_POLL_INTERVAL=3
CLOUD_WORKER_HEARTBEAT_INTERVAL=15
CLOUD_WORKER_CREDENTIAL_ID=$CRED_ID
CLOUD_WORKER_CREDENTIAL_UID=$CRED_UID
# Issue #7358：浏览器缓存根按目标机架构分目录，异架构缓存（镜像/旧任务留下的
# x86-64 产物）不会被本机复用；puppeteer/playwright 按此变量写各自缓存。
PUPPETEER_CACHE_DIR=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/puppeteer
PLAYWRIGHT_BROWSERS_PATH=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/playwright
EOF
  # [devbox 上架 2026-12-02] 沙箱 worker 必须能拿到 CLOUD_WORKER_PROVIDER 平台的
  # adapter——注册表的 GRAPESANDBOX_DISABLED_PLATFORMS 若被部署环境显式设置（下架
  # 语义），会挡掉 worker 侧模板扫描/引擎探测链路（每分钟 "no adapter ... skipped"，
  # 模板恒空）。worker 按 platform 安装，自证该平台可用：显式清空该开关，除非部署者
  # 特意通过 SANDBOX_KEEP_DISABLED_PLATFORMS=1 保留环境级下架。
  if [ "${SANDBOX_KEEP_DISABLED_PLATFORMS:-0}" != "1" ]; then
    printf 'GRAPESANDBOX_DISABLED_PLATFORMS=\n' >> "$ENV_FILE"
  fi
else
  cat > "$ENV_FILE" <<EOF
RUNTIME_TOKEN=$TOKEN
RUNTIME_SERVER_URL=$SERVER
RUNTIME_DEVICE_NAME=$DEVICE
RUNTIME_MAX_CONCURRENT_TASKS=$MAX_CONCURRENT_TASKS
RUNTIME_MAX_CONCURRENT_SOURCE=$MAX_CONCURRENT_SOURCE
RUNTIME_POLL_INTERVAL=3
RUNTIME_HEARTBEAT_INTERVAL=15
# Issue #7358：浏览器缓存根按目标机架构分目录，异架构缓存（镜像/旧任务留下的
# x86-64 产物）不会被本机复用；puppeteer/playwright 按此变量写各自缓存。
PUPPETEER_CACHE_DIR=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/puppeteer
PLAYWRIGHT_BROWSERS_PATH=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/playwright
EOF
fi
# 配置目录事实键随受管块写入（worker 读侧消费；保留行过滤表已排除该键）。
# 仅自定义目录实例写：默认目录安装不落键（读侧回落共享路径，且不得污染
# 既有 GRAPE_CONFIG_DIR 消费者）。
if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ]; then
  printf 'GRAPE_WORKER_CONFIG_DIR=%s\n' "$CFG_DIR_FACT" >> "$ENV_FILE"
fi
# 最终 unit 名写入受管块：自动升级继承 runtime.env 后复用同名 unit。
printf 'GRAPE_WORKER_SERVICE_UNIT_NAME=%s\n' "$SERVICE_NAME" >> "$ENV_FILE"
# 非本形态重写的自管键从旧文件保留（受管 heredoc 截断重写
# 会把整文件换掉，两个自管键不在保留行过滤表内，若不显式补回会静默丢键）：
# ① 非 root 安装不重写 GRAPE_ALLOW_ROOT_ENGINE（运维手写的 0/1 原样保留；
#    root 形态由下方放行块按快照回写）；
# ② 非 sandbox 安装不重写 GRAPESANDBOX_DISABLED_PLATFORMS（环境级下架配置保留；
#    sandbox 形态由上方平台自证清空覆盖）。
if [ "$ROOT_MODE" != "1" ] && [ -n "${_PREV_ALLOW_ROOT:-}" ]; then
  printf 'GRAPE_ALLOW_ROOT_ENGINE=%s\n' "$_PREV_ALLOW_ROOT" >> "$ENV_FILE"
fi
# R1：sandbox + SANDBOX_KEEP_DISABLED_PLATFORMS=1 逃生门形态下沙箱块
# 不写该键（保留环境级下架语义），旧值同样必须补回——否则受管表剔除 + 沙箱块不写
# + 补回块按 sandbox 跳过三路皆空，环境级下架清单静默消失、语义反转。
if [ -n "${_PREV_DISABLED_PLATFORMS:-}" ] && \
   { [ "$CRED_TYPE" != "sandbox" ] || [ "${SANDBOX_KEEP_DISABLED_PLATFORMS:-0}" = "1" ]; }; then
  printf 'GRAPESANDBOX_DISABLED_PLATFORMS=%s\n' "$_PREV_DISABLED_PLATFORMS" >> "$ENV_FILE"
fi
# Issue #4526（A 档）：安装期模型校验逃生门模板（注释示例，默认不启用）。
# 启用后 engine_model --check 会显式打印「模型检查已跳过（人工指定）」，绝不静默通过；
# 该键写进 ENV_FILE 后安装脚本也会读取（见 §5.9 hermes_model_gate 前的抬升逻辑）。
if ! grep -q '^# GRAPE_MODEL_CHECK_DISABLED=' "$ENV_FILE" 2>/dev/null; then
  printf '# GRAPE_MODEL_CHECK_DISABLED=1  # emergency: skip install-time model check (hermes engine only; skip is always logged explicitly)\n' >> "$ENV_FILE"
fi
if ! grep -q '^# RUNTIME_EXCLUDE_ENGINES=' "$ENV_FILE" 2>/dev/null; then
  printf '# RUNTIME_EXCLUDE_ENGINES=cursor,codearts  # local engines to skip discovery/probe entirely (comma-separated)\n' >> "$ENV_FILE"
fi
if ! grep -q '^# DEVOPS_WORKSPACE_DIR=' "$ENV_FILE" 2>/dev/null; then
  printf '# Task root priority: DEVOPS_WORKSPACE_DIR > CHAT_CWD_BASE > ~/grape-workspaces\n' >> "$ENV_FILE"
  printf '# DEVOPS_WORKSPACE_DIR=$HOME/grape-workspaces\n' >> "$ENV_FILE"
  printf '# CHAT_CWD_BASE=$HOME/grape_workspace\n' >> "$ENV_FILE"
  printf '# Legacy prefix map (comma-separated src=dst): RUNTIME_CWD_PREFIX_MAP=/root=$HOME,/home/grape=$HOME\n' >> "$ENV_FILE"
fi
# root 安装必须把放行写进 ENV_FILE（Issue #3602）：agent.py 在 geteuid()==0 且没有
# GRAPE_ALLOW_ROOT_ENGINE=1 时以退出码 78 拒绝启动。原先放行只写进两处 ——
# systemd drop-in 30-allow-root.conf 和生成的 start-worker.sh —— 而这两份文件
# 都会被「升级验证失败 → 回滚」一起退回旧版。结果：新代码 + 旧启动脚本 = 每次重启
# 都 78，安装脚本再判启动失败，继续回滚，形成死循环（2026-11-20 一台无 systemd、
# 无 hostname 的容器实测）。ENV_FILE 在两条启动路径上都会被 source（systemd 的
# EnvironmentFile= / start-worker.sh 的 set -a; . ENV_FILE），写在这里跟着环境文件
# 走，回滚也带不走。已存在该键则不动（尊重运维手写的 0/1）。
if [ "$ROOT_MODE" = "1" ]; then
  if [ -n "$_PREV_ALLOW_ROOT" ]; then
    printf 'GRAPE_ALLOW_ROOT_ENGINE=%s\n' "$_PREV_ALLOW_ROOT" >> "$ENV_FILE"
  else
    printf 'GRAPE_ALLOW_ROOT_ENGINE=1\n' >> "$ENV_FILE"
  fi
fi
# 追加旧配置中保留的自定义 keys（防重装/升级丢 key → opencode 401 / aishell 无凭据）
if [ -n "$_PRESERVED_KEYS" ]; then
  printf '%s\n' "$_PRESERVED_KEYS" >> "$ENV_FILE"
fi
# opencode 模型 provider 引用 {env:HERMES_CUSTOM_*}（worker 侧 opencode.json）。
# worker 以 systemd/nohup 运行时无交互 shell 环境变量，安装时若环境存在该变量则一并写入，
# 避免重装后 opencode 模型调用 401（2026-08-17 事故链之二 / 2026-08-28 OPENGW key 缺失）。
# key 值不硬编码进脚本，安装时通过环境变量传入：
#   export HERMES_CUSTOM_API_DEEPSEEK_COM_API_KEY=xxx HERMES_CUSTOM_OPENGW_CLOUDDEVELOPER_CLUB_API_KEY=yyy && curl ... | bash
# 支持的 key 列表（新增 key 只需在此数组追加一行）：
_HERMES_API_KEYS=(
  HERMES_CUSTOM_API_DEEPSEEK_COM_API_KEY
  HERMES_CUSTOM_OPENGW_CLOUDDEVELOPER_CLUB_API_KEY
  OPENGW_API_KEY
)
for _key_name in "${_HERMES_API_KEYS[@]}"; do
  _key_value="${!_key_name:-}"
  if [ -n "$_key_value" ]; then
    # 去重：旧文件已有同名 key 则不重复写
    if ! grep -q "^${_key_name}=" "$ENV_FILE" 2>/dev/null; then
      printf '%s=%s\n' "$_key_name" "$_key_value" >> "$ENV_FILE"
    fi
  fi
done
unset _key_name _key_value
chmod 600 "$ENV_FILE" 2>/dev/null || true
log "Runtime config written to $ENV_FILE (token + controller address)"

# ===== 5.4 包管理器安装助手（jq / bwrap / sshpass 共用）=====
# 安装段就是升级通道（重跑即升级）：缺总超时上界时，出口被黑洞（SYN 无响应）或镜像
# 逐个重试会把「某个可选依赖装不上」放大成「升级流程挂住」。每包总预算默认 90s
# （GRAPE_PKG_INSTALL_TIMEOUT 覆盖）；超时不重试——网络黑洞下重试只延长卡住时间；
# 非超时失败（dpkg 锁竞争、镜像 5xx 属瞬态）最多重试一次。
# stderr 只留尾部三行进日志：运维可区分 DNS 失败 / 连接超时 / 包不存在 / 锁竞争，
# 而不是一句 install failed。退出码 124 单独记为超时，与安装失败区分。
# 来源=五源登记：<undecided: 需要受限网络（镜像慢/不可达）下各包管理器单包安装耗时分布与
# 升级总时延预算的测量>。INSUFFICIENT DATA TO VERIFY。当前值仅作安全兼容默认（网络黑洞/
# SYN 无响应时给单包安装封顶），可被 GRAPE_PKG_INSTALL_TIMEOUT 覆盖；
# 登记见 docs/issue-6422/pending-values.md。
PKG_INSTALL_TIMEOUT="${GRAPE_PKG_INSTALL_TIMEOUT:-90}"

_pkg_manager() {
  if command -v apt-get >/dev/null 2>&1; then echo apt
  elif command -v yum >/dev/null 2>&1; then echo yum
  elif command -v apk >/dev/null 2>&1; then echo apk
  else return 1
  fi
}

_pkg_dump_stderr() {
  [ -s "$1" ] || return 0
  while IFS= read -r _line; do log "  $_line"; done < <(tail -n 3 "$1")
}

# 单次调用：总预算由 timeout 包裹，stderr 落文件供归因。返回命令退出码（124=超时）。
# 必须以 if 承接命令替换的退出码——直接赋值会继承子命令状态，set -e 下网络失败会
# 终止整个安装脚本，比「装不上」更糟。
_pkg_run() {
  _pkg_err="$1"; shift
  if _pkg_stdout="$(timeout "$PKG_INSTALL_TIMEOUT" "$@" 2>"$_pkg_err")"; then
    return 0
  else
    return $?
  fi
}

# pkg_install <apt|yum|apk> <package>：0=已安装、1=失败、124=超时（均写归因日志）。
pkg_install() {
  _pi_mgr="$1"; _pi_pkg="$2"
  _pi_err="${TMPDIR:-/tmp}/grape-pkg-$$.log"
  : > "$_pi_err" 2>/dev/null || true
  _pi_try=1
  while :; do
    _pi_rc=0
    case "$_pi_mgr" in
      apt)
        # apt/dpkg 只有单请求超时与重试次数、没有总上界，总预算由 timeout 给。
        # 来源=五源登记：DPkg::Lock::Timeout=30 / Acquire::Retries=1 /
        # Acquire::http::Timeout=15 / Acquire::https::Timeout=15 均
        # <undecided: 需要安装机并发 apt/dpkg 锁等待时长与镜像单请求 P95 时延的测量>，
        # INSUFFICIENT DATA TO VERIFY。当前值仅作安全兼容默认（无 env 覆盖，总预算由
        # PKG_INSTALL_TIMEOUT 兜底）；登记见 docs/issue-6422/pending-values.md。
        _pkg_run "$_pi_err" env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
          -o DPkg::Lock::Timeout=30 -o Acquire::Retries=1 \
          -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 "$_pi_pkg" || _pi_rc=$?
        ;;
      yum)
        # 来源=五源登记：--setopt=timeout=15 / --setopt=retries=1 均
        # <undecided: 需要安装机 yum 镜像单请求 P95 时延与瞬态失败率测量>，
        # INSUFFICIENT DATA TO VERIFY。当前值仅作安全兼容默认（无 env 覆盖，总预算由
        # PKG_INSTALL_TIMEOUT 兜底）；登记见 docs/issue-6422/pending-values.md。
        _pkg_run "$_pi_err" yum install -y -q \
          --setopt=timeout=15 --setopt=retries=1 "$_pi_pkg" || _pi_rc=$?
        ;;
      apk)
        _pkg_run "$_pi_err" apk add --no-cache "$_pi_pkg" || _pi_rc=$?
        ;;
      *)
        log "Warning: unknown package manager '$_pi_mgr' (cannot install $_pi_pkg)"
        rm -f "$_pi_err"; return 1
        ;;
    esac
    if [ "$_pi_rc" = "0" ]; then
      rm -f "$_pi_err"; return 0
    fi
    if [ "$_pi_rc" = "124" ]; then
      log "Warning: $_pi_pkg install timed out after ${PKG_INSTALL_TIMEOUT}s (package mirror unreachable); not retrying"
      _pkg_dump_stderr "$_pi_err"
      rm -f "$_pi_err"; return 124
    fi
    # 冷镜像索引为空时 install 报 Unable to locate package：只在这种情况下付一次
    # 有界 update，避免每次升级都经历一遍 update 的网络窗口。
    if [ "$_pi_mgr" = "apt" ] && [ "$_pi_try" = "1" ] \
        && grep -q "Unable to locate package" "$_pi_err" 2>/dev/null; then
      log "Warning: apt index missing for $_pi_pkg, refreshing index once"
      _pi_rc=0
      # Acquire::Retries=1 / http(s)::Timeout=15 同上：五源登记 undecided，INSUFFICIENT DATA TO VERIFY
      # （无 env 覆盖）；登记见 docs/issue-6422/pending-values.md。
      _pkg_run "$_pi_err" env DEBIAN_FRONTEND=noninteractive apt-get update -qq \
        -o Acquire::Retries=1 -o Acquire::http::Timeout=15 \
        -o Acquire::https::Timeout=15 || _pi_rc=$?
      if [ "$_pi_rc" = "0" ]; then
        _pi_try=2
        continue
      fi
      if [ "$_pi_rc" = "124" ]; then
        log "Warning: apt-get update timed out after ${PKG_INSTALL_TIMEOUT}s (package mirror unreachable); not retrying"
      else
        log "Warning: apt-get update failed (rc=$_pi_rc); cannot refresh index for $_pi_pkg"
      fi
      _pkg_dump_stderr "$_pi_err"
      rm -f "$_pi_err"; return "$_pi_rc"
    fi
    if [ "$_pi_try" -ge 2 ]; then
      log "Warning: $_pi_pkg install failed (rc=$_pi_rc) after retry"
      _pkg_dump_stderr "$_pi_err"
      rm -f "$_pi_err"; return "$_pi_rc"
    fi
    log "Warning: $_pi_pkg install failed (rc=$_pi_rc), retrying once"
    _pkg_dump_stderr "$_pi_err"
    _pi_try=2
  done
}

# install_pkg <package>：按可用包管理器装一次；无包管理器或失败返回非零（已记归因）。
install_pkg() {
  _ip_mgr="$(_pkg_manager || true)"
  if [ -z "$_ip_mgr" ]; then
    log "Warning: neither apt/yum/apk found, cannot auto-install $1"
    return 1
  fi
  pkg_install "$_ip_mgr" "$1"
}

# ===== 5.5 安装 bwrap（agent 文件系统隔离锁；三态探测，仅缺失时安装）=====
_BWRAP_STATE="missing"
_bwrap_probe_diag=""
_BWRAP_BIN=""
_bwrap_detect() {
  _BWRAP_STATE="missing"
  _bwrap_probe_diag=""
  _BWRAP_BIN=""
  if ! _BWRAP_BIN="$(command -v bwrap 2>/dev/null)"; then
    _BWRAP_BIN=""
    return 0
  fi
  if _bwrap_probe_diag="$("$_BWRAP_BIN" --ro-bind / / --proc /proc --dev /dev sh -c 'exit 0' 2>&1)"; then
    _BWRAP_STATE="usable"
  else
    _BWRAP_STATE="present-but-limited"
  fi
}
_bwrap_install_package() {
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update -qq >/dev/null 2>&1 || true
    apt-get install -y -qq bubblewrap >/dev/null 2>&1 || log "Warning: apt bwrap install failed"
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y -q bubblewrap >/dev/null 2>&1 || log "Warning: dnf bwrap install failed"
  elif command -v yum >/dev/null 2>&1; then
    yum install -y -q bubblewrap >/dev/null 2>&1 || log "Warning: yum bwrap install failed"
  else
    log "Warning: neither apt, dnf nor yum found, cannot auto-install bwrap"
    return 0
  fi
  _bwrap_target="$(command -v bwrap 2>/dev/null || true)"
  if [ -z "$_bwrap_target" ] && [ -e /usr/bin/bwrap ]; then
    _bwrap_target="/usr/bin/bwrap"
  fi
  if [ -n "$_bwrap_target" ] && [ -e "$_bwrap_target" ]; then
    chmod u+s "$_bwrap_target" || log "Warning: failed to set bwrap setuid bit on $_bwrap_target"
    if command -v dpkg-statoverride >/dev/null 2>&1; then
      dpkg-statoverride --add root root 4755 "$_bwrap_target" >/dev/null 2>&1 || true
    fi
  else
    log "Warning: bwrap binary not found after package install; skipping setuid setup"
  fi
}
install_bwrap() {
  _bwrap_detect
  case "$_BWRAP_STATE" in
    usable)
      log "bwrap already usable (agent filesystem isolation lock ready)"
      return 0
      ;;
    present-but-limited)
      log "Warning: bwrap is present but isolation probe failed (present-but-limited); keeping the existing bwrap unchanged"
      log "Diagnostic: ${_bwrap_probe_diag:-probe exited non-zero with no output}"
      log "Remediation: run 'bwrap --ro-bind / / --proc /proc --dev /dev sh -c exit 0' to reproduce, fix the reported restriction, or upgrade bwrap manually if the installed version lacks a required option"
      return 0
      ;;
  esac
  if [ "$ROOT_MODE" = "1" ]; then
    log "Installing bwrap (bubblewrap) + relaxing AppArmor restriction (setuid)..."
    _bwrap_install_package
    _bwrap_detect
    if [ "$_BWRAP_STATE" = "usable" ]; then
      log "bwrap installed (agent filesystem isolation lock ready)"
    else
      log "Warning: bwrap still unusable after install -- filesystem lock downgraded OFF (worker runs normally)"
    fi
  else
    # Issue #6503：bwrap（bubblewrap）只有 Linux 版。在 macOS 上照样输出 apt/dpkg 命令，
    # 等于让用户去执行一条本机不存在的命令——按平台分支，非 Linux 直接说明该锁不适用。
    _bwrap_os="$(uname -s 2>/dev/null || /bin/uname -s 2>/dev/null || /usr/bin/uname -s 2>/dev/null || true)"
    case "$_bwrap_os" in
      Linux|"")
        log "Hint: no usable bwrap detected (needed by agent filesystem isolation). To enable, re-run this script as root (add --root), or manually run:"
        log "  sudo apt-get install -y bubblewrap && sudo dpkg-statoverride --add root root 4755 ${_BWRAP_BIN:-/usr/bin/bwrap}"
        log "  (without bwrap the worker still runs, only the filesystem isolation lock is off)"
        ;;
      *)
        log "Hint: bwrap is Linux-only and unavailable on this platform -- filesystem isolation lock off (worker runs normally)"
        ;;
    esac
  fi
}

if [ "$CRED_TYPE" = "sandbox" ]; then
  log "Sandbox worker mode: skipping bwrap (engines live in remote cloud sandboxes, no local isolation needed)"
else
  install_bwrap
fi

# ===== 5.6 安装 sshpass（SRE 远程部署密码认证；root 自动装）=====
install_sshpass() {
  if command -v sshpass >/dev/null 2>&1; then
    log "sshpass already usable (SRE remote deploy password auth)"
    return 0
  fi
  install_pkg sshpass || log "Warning: sshpass install failed (SRE remote deploy password auth unavailable)"
  # 安装结果以命令实际可见为准：失败被吞时仍打印 installed 会把失败记成成功。
  if command -v sshpass >/dev/null 2>&1; then
    log "sshpass installed (SRE remote deploy password auth)"
  fi
}
if [ "$ROOT_MODE" = "1" ]; then
  install_sshpass
fi

# ===== 5.7 安装 jq（技能链路取字段依赖；root 自动装，普通用户提示）=====
# coding-runbook / grape-test-coding 的 CASES 判定普遍以 `jq -r` 提取 CLI 字段；
# 镜像若带 exit-3 占位桩，链路静默取空并引发下游失败（Issue #6422）。
# 判据唯一实现在包内 src/domains/runtime/engine/jq_guard.py（worker 启动期同一份）。
# 安装态优先让包内探针下结论，只有旧包没有该模块 / venv 不可用时才退回内联兜底——
# 两处各写一份判据时，探针输入或期望值一改就只剩一处生效（PR #3427 F2 / REQ-D14）。
# 都不看 `command -v jq`：exit-3 占位桩同样命中 which，只查存在性测不出桩。
_jq_probe_py() {
  [ -x "$VENV/bin/python" ] || return 2
  "$VENV/bin/python" -c '
import sys
sys.path.insert(0, sys.argv[1])
try:
    from src.domains.runtime.engine.jq_guard import STATUS_OK, contract_probe
except ImportError:
    raise SystemExit(2)
raise SystemExit(0 if contract_probe().get("status") == STATUS_OK else 10)
' "$INSTALL_DIR" >/dev/null 2>&1
}
_jq_bin_contract() {
  _exe="$1"
  [ -n "$_exe" ] && [ -x "$_exe" ] || return 1
  "$_exe" --version >/dev/null 2>&1 || return 1
  [ "$(printf '{"a":1}' | "$_exe" -r .a 2>/dev/null)" = "1" ] || return 1
  _jq_dir="${TMPDIR:-/tmp}/grape-jq-contract-$$"
  mkdir -p "$_jq_dir" || return 1
  printf '%s\n' '{"number": 1, "title": "demo", "labels": ["auto-pr"]}' > "$_jq_dir/want.json"
  printf '%s\n' '{"number": 1, "title": "demo", "labels": ["auto-pr"]}' > "$_jq_dir/target.json"
  printf '%s\n' '{"number": 1, "title": "other", "labels": ["auto-pr"]}' > "$_jq_dir/neg.json"
  _jq_expr='has("number") and .title == $want[0].title and .labels == $want[0].labels'
  _jq_rc_pos=0
  "$_exe" -e --slurpfile want "$_jq_dir/want.json" "$_jq_expr" "$_jq_dir/target.json" >/dev/null 2>&1 || _jq_rc_pos=$?
  _jq_rc_neg=0
  "$_exe" -e --slurpfile want "$_jq_dir/want.json" "$_jq_expr" "$_jq_dir/neg.json" >/dev/null 2>&1 || _jq_rc_neg=$?
  _jq_rc_arg=0
  "$_exe" -n -e --argjson want '{"a": 1}' '$want.a == 1' >/dev/null 2>&1 || _jq_rc_arg=$?
  _jq_rc_unk=0
  _jq_unk_out="$("$_exe" --grape-unsupported-jq-option -n . 2>&1)" || _jq_rc_unk=$?
  rm -f "$_jq_dir/want.json" "$_jq_dir/target.json" "$_jq_dir/neg.json"
  rmdir "$_jq_dir" 2>/dev/null || true
  [ "$_jq_rc_pos" = "0" ] && [ "$_jq_rc_neg" = "1" ] && [ "$_jq_rc_arg" = "0" ] || return 1
  [ "$_jq_rc_unk" != "0" ] || return 1
  case "$_jq_unk_out" in *Traceback*) return 1 ;; esac
  return 0
}
_jq_ok() {
  _jq_rc=0
  _jq_probe_py || _jq_rc=$?
  case "$_jq_rc" in
    0|10) return "$_jq_rc" ;;
  esac
  _jq_bin_contract "$(command -v jq 2>/dev/null || true)"
}
_real_jq_path() {
  for _cand in "$INSTALL_DIR/bin/jq" /usr/local/bin/jq /usr/bin/jq /bin/jq; do
    if [ -x "$_cand" ] && _jq_bin_contract "$_cand"; then echo "$_cand"; return 0; fi
  done
  return 1
}
_clean_jq_shim() {
  _real="$(_real_jq_path 2>/dev/null || true)"
  [ -n "$_real" ] || return 0
  for _shim in "$HOME/.local/bin/jq" /root/.local/bin/jq; do
    [ -e "$_shim" ] || continue
    [ "$_shim" = "$_real" ] && continue
    if _jq_bin_contract "$_shim"; then continue; fi
    if ln -sf "$_real" "$_shim" 2>/dev/null || rm -f "$_shim" 2>/dev/null; then
      log "Replaced unusable jq shim at $_shim -> $_real"
    else
      log "Warning: unusable jq shim at $_shim could not be replaced"
    fi
  done
}
# 受限网络兜底：安装包按架构携带静态 jq（jq-<arch>/jq，沿用 python-<arch>/ 布局）。
# 在线包管理器路径被镜像不可达阻断时，主控下发的包本身仍可完成升级。
_bundled_jq() {
  _bj="$INSTALL_DIR/jq-$TARGET_ARCH/jq"
  [ -f "$_bj" ] || return 1
  echo "$_bj"
}
_install_bundled_jq() {
  _bj="$(_bundled_jq)" || return 1
  mkdir -p "$INSTALL_DIR/bin"
  if ! cp "$_bj" "$INSTALL_DIR/bin/jq" 2>/dev/null || ! chmod 755 "$INSTALL_DIR/bin/jq"; then
    log "Warning: failed to install bundled jq (source: $_bj)"
    return 1
  fi
  export PATH="$INSTALL_DIR/bin:$PATH"
  # root：装进 /usr/local/bin——PATH 上先于 /usr/bin 的 exit-3 占位桩，且后续启动的
  # worker（systemd/nohup 新环境）同样可见；非 root 只落安装目录，由提示给出 PATH。
  if [ "$ROOT_MODE" = "1" ] && cp "$_bj" /usr/local/bin/jq 2>/dev/null \
      && chmod 755 /usr/local/bin/jq; then
    log "jq installed to /usr/local/bin/jq from bundled binary ($TARGET_ARCH)"
  fi
  log "jq installed from bundled binary ($TARGET_ARCH -> $INSTALL_DIR/bin/jq)"
}
install_jq() {
  _clean_jq_shim
  if _jq_ok; then
    log "jq already usable ($(jq --version 2>/dev/null))"
    return 0
  fi
  if [ "$ROOT_MODE" = "1" ]; then
    log "Installing jq (runtime skill field extraction dependency)..."
    install_pkg jq || log "Warning: jq install failed; trying bundled static jq if present"
    if ! _jq_ok; then
      _install_bundled_jq || true
    fi
    _clean_jq_shim
    if _jq_ok; then
      log "jq installed ($(jq --version 2>/dev/null))"
    else
      log "Warning: jq still unusable after install -- skill pipelines will warn at worker startup (Issue #6422)"
    fi
  else
    if _install_bundled_jq && _clean_jq_shim && _jq_ok; then
      log "Hint: bundled jq installed at $INSTALL_DIR/bin/jq; add it to PATH for skill pipelines:"
      log "  export PATH=\"$INSTALL_DIR/bin:\$PATH\""
    else
      log "Hint: no usable jq detected (needed by skill pipelines for field extraction). To enable, re-run this script as root (add --root), or manually run:"
      log "  sudo apt-get install -y jq   # or: sudo yum install -y jq / sudo apk add jq"
      log "  (without jq the worker still runs, but coding-runbook step parsing will warn)"
    fi
  fi
}
install_jq


# ===== 5.8 codearts 目录信任预配置（Issue #471 C2）=====
# codearts CLI 的 folder-trust 闸门在无 TTY（systemd/nohup）环境下对未信任
# 目录直接 exit 1。把 worker 安装目录与 codearts tasks 目录合并进
# ~/.codeartsdoer/cli-data/settings.json 的 trustedFolders（保留已有配置）。
# ⚠️ Issue #471 QA S4：合并语义（保留 enabled 标志、trustedFolders 并入、
# 保留其它顶层键）与 src/domains/runtime/agents/codearts.write_trust_settings 逐条对齐——
# 修改任意一处必须同步另一处（worker 运行态用 Python 版，安装态用本段自包含实现）。
provision_codearts_trust() {
  command -v codearts >/dev/null 2>&1 || return 0
  _oc_data="$HOME/.codeartsdoer/cli-data"
  mkdir -p "$_oc_data"
  _oc_tasks="${CODEARTS_TASKS_DIR:-/var/cache/codearts-tasks}"
  # 优先复用安装包内 Python 实现（与运行态同一份逻辑，防漂移）；不可用时回退内联版
  if [ -x "$VENV/bin/python" ]; then
    "$VENV/bin/python" -c "
import sys
sys.path.insert(0, '$INSTALL_DIR')
try:
    from src.domains.runtime.engine.codearts import write_trust_settings
except ImportError:  # M0 之前的包，函数仍在 agents 命名空间
    from src.domains.runtime.agents.codearts import write_trust_settings
write_trust_settings('$_oc_data', ['$INSTALL_DIR', '$_oc_tasks'])
" && log "codearts folder trust configured (write_trust_settings: trustedFolders += $INSTALL_DIR)" && return 0
  fi
  python3 - "$_oc_data/settings.json" "$INSTALL_DIR" "$_oc_tasks" <<'PYEOF' || log "Warning: codearts trust config write failed (does not affect worker registration)"
import json, os, sys
path, dirs = sys.argv[1], sys.argv[2:]
settings = {}
try:
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            settings = loaded
except Exception:
    settings = {}
sec = settings.get("security") if isinstance(settings.get("security"), dict) else {}
ft = sec.get("folderTrust") if isinstance(sec.get("folderTrust"), dict) else {}
if "enabled" not in ft:
    ft["enabled"] = True
folders = sec.get("trustedFolders") if isinstance(sec.get("trustedFolders"), list) else []
for d in dirs:
    if d and d not in folders:
        folders.append(d)
sec["folderTrust"], sec["trustedFolders"] = ft, folders
settings["security"] = sec
with open(path, "w", encoding="utf-8") as f:
    json.dump(settings, f, indent=2)
PYEOF
  log "codearts folder trust configured (trustedFolders += $INSTALL_DIR)"
}
provision_codearts_trust

# ===== 5.8b codearts run 模式 KERNEL_DATA_DIR 启动期自愈（Issue #5370）=====
# 安装器 wrapper（~/.codeartsdoer/installers/codearts）无条件 export
# KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"，覆盖平台为 per-task 数据目录注入的
# 值 → 预写的写权限白名单（global.json write/edit=allow）从未生效，无 TTY 下
# Write/Edit 一律被拒而任务仍记 completed。这里把该行改写为默认值语义
# （KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"）：平台注入优先、
# 未注入行为不变。codearts 重装会重建 wrapper，故运行期由 start-worker.sh 与 systemd
# ExecStartPre 复用同一函数自愈（单一实现 = scripts/codearts_cli_data_provision.sh）。
if [ -f "$INSTALL_DIR/scripts/codearts_cli_data_provision.sh" ]; then
  # shellcheck source=scripts/codearts_cli_data_provision.sh
  . "$INSTALL_DIR/scripts/codearts_cli_data_provision.sh"
  provision_codearts_cli_data_default || \
    log "Warning: codearts KERNEL_DATA_DIR provisioning reported failure (does not affect worker registration)"
else
  log "Warning: scripts/codearts_cli_data_provision.sh missing from package (skip codearts KERNEL_DATA_DIR provisioning)"
fi

# ===== 5.9 codegraph 预装（Issue #666 M4：project-info 分析引擎，best-effort 不阻断注册）=====
# 分发形式：npm 平台二进制包 @colbymchenry/codegraph（自包含 node 运行时 + Rust 内核，非 pip 包）。
# 优先级：已装跳过 → npm 在线安装 → 随包 install-codegraph.sh 离线安装（需 tgz）→ 告警跳过。
# 缺失只影响知识基线全量生成（服务端/本地分析降级 + 显式告警），worker 正常注册运行。
install_codegraph() {
  if command -v codegraph >/dev/null 2>&1; then
    log "codegraph already present ($(codegraph --version 2>/dev/null || echo unknown)), skipping"
    return 0
  fi
  if command -v npm >/dev/null 2>&1; then
    log "Installing codegraph (npm install -g @colbymchenry/codegraph)..."
    if timeout 300 npm install -g @colbymchenry/codegraph >/dev/null 2>&1 && command -v codegraph >/dev/null 2>&1; then
      log "codegraph installed ($(codegraph --version 2>/dev/null || echo unknown))"
      return 0
    fi
    log "Warning: codegraph npm install failed"
  fi
  if [ -f "$INSTALL_DIR/scripts/install-codegraph.sh" ]; then
    log "Trying bundled offline installer scripts/install-codegraph.sh..."
    bash "$INSTALL_DIR/scripts/install-codegraph.sh" --src "$INSTALL_DIR/scripts" && command -v codegraph >/dev/null 2>&1 && \
      log "codegraph installed offline" && return 0
    log "Warning: offline codegraph install unavailable (no matching platform tgz bundled)"
  fi
  log "Warning: codegraph NOT installed -- project-info full generation degraded with explicit warning."
  log "  Hint: install Node.js then npm install -g @colbymchenry/codegraph, or place platform tgz in scripts/ and re-run"
  return 0
}
install_codegraph

# codegraph 可用性校验（Issue #666 验收：缺失显式告警，不 fail）
if command -v codegraph >/dev/null 2>&1; then
  log "codegraph check OK: $(codegraph --version 2>/dev/null || echo 'present')"
else
  log "Warning: codegraph check FAILED ('codegraph --version' not available); worker runs fine, knowledge baseline will be degraded"
fi

install_android_toolchain() {
  if [ "$WITH_ANDROID_TOOLCHAIN" != "1" ]; then
    log "Android/Gradle toolchain not requested (pass --with-android-toolchain to preinstall)"
    return 0
  fi
  if [ ! -f "$INSTALL_DIR/scripts/install-android-toolchain.sh" ]; then
    log "Warning: scripts/install-android-toolchain.sh missing from package (skip optional Android toolchain install)"
    return 0
  fi
  log "Installing Android/Gradle toolchain (Gradle ${GRADLE_VERSION:-8.13}, Android SDK ${ANDROID_COMPILE_SDK:-35})..."
  if bash "$INSTALL_DIR/scripts/install-android-toolchain.sh" --prefix "${ANDROID_TOOLCHAIN_PREFIX:-/opt}"; then
    log "Android/Gradle toolchain installed"
    if ! grep -q '^ANDROID_HOME=' "$ENV_FILE" 2>/dev/null; then
      printf 'ANDROID_HOME=%s\nANDROID_SDK_ROOT=%s\nGRADLE_USER_HOME=%s\n' \
        "${ANDROID_HOME:-${ANDROID_TOOLCHAIN_PREFIX:-/opt}/android-sdk}" \
        "${ANDROID_SDK_ROOT:-${ANDROID_HOME:-${ANDROID_TOOLCHAIN_PREFIX:-/opt}/android-sdk}}" \
        "${GRADLE_USER_HOME:-${ANDROID_TOOLCHAIN_PREFIX:-/opt}/gradle-user-home}" >> "$ENV_FILE"
    fi
  else
    log "Warning: Android/Gradle toolchain install failed; run scripts/install-android-toolchain.sh manually, preflight will report env_missing until then"
  fi
  return 0
}
install_android_toolchain


# 进程会话号（Issue #6503）：BSD/macOS 的 ps 只认 sess=，GNU 只认 sid=。照 GNU 写法在
# macOS 上取值时 ps 报「keyword not found」，报错文本连同合法关键字清单会落到 stdout；
# 拿它当会话号比较，任何两个进程都「同会话」——真脱离被判危险、假脱离也判不出来。
# 两种写法依次探测，取不到时回显空串（调用方只把空值当「未知」而不当作「同会话」）。
# 用法：proc_sid <pid>
proc_sid() {
  local _sid=""
  _sid="$(ps -o sess= -p "${1:-$$}" 2>/dev/null | tr -d '[:space:]')" || true
  case "$_sid" in
    ""|*[!0-9]*) _sid="" ;;   # 非纯数字 = ps 的关键字清单/报错文本，丢弃
  esac
  if [ -z "$_sid" ]; then
    _sid="$(ps -o sid= -p "${1:-$$}" 2>/dev/null | tr -d '[:space:]')" || true
    case "$_sid" in
      ""|*[!0-9]*) _sid="" ;;
    esac
  fi
  printf '%s\n' "$_sid"
}

# ===== 后台启动：真脱离父会话（容器 `curl | bash` 场景必修，2026-11-20）=====
# 容器/无 systemd 时旧实现 `setsid nohup "$START_SCRIPT" ... &`(a) 依赖脚本可执行位与 shebang，
# 失败时因为 `&` 不会中止脚本、日志看起来仍正常；(b) 与验证可用的手动命令
# `setsid bash /opt/grape/start-worker.sh &` 不等价。父 shell 退出后进程被一起回收。
# 这里改为显式 bash + setsid --fork，并校验新进程 SID ≠ 安装脚本 SID（同 SID 就是没脱离），
# 失败时打印手动命令而不是假装成功。
# 用法：start_background_detached "<脚本>" "<日志>" → 成功 echo PID，返回 0；未脱离返回 2；失败 1
start_background_detached() {
  local _script="${1:?}" _log="${2:?}"
  local _pidfile="$INSTALL_DIR/data/worker.pid"
  local _self_sid _pid _sid _i _has_setsid=""
  _self_sid="$(proc_sid $$)"
  rm -f "$_pidfile" 2>/dev/null || true      # 旧 pidfile 会掩盖新进程
  local _setsid_fork=""
  if command -v setsid >/dev/null 2>&1; then
    _has_setsid=1
    # --fork 是 util-linux 2.24+ 才有的；先探测，不支持就退到普通 setsid（它会按需 fork）
    if setsid --fork true >/dev/null 2>&1; then _setsid_fork=1; fi
  fi
  # 双 fork：放进短命子 shell 里启动，父 shell 立刻退出 → 进程被 init/pid1 收养，
  # 与安装脚本既不同会话、也无父子关系（容器里 `curl | bash` 结束时最彻底的一种脱离）。
  if [ -n "$_setsid_fork" ]; then
    ( setsid --fork bash "$_script" >> "$_log" 2>&1 < /dev/null & )
  elif command -v setsid >/dev/null 2>&1; then
    ( setsid bash "$_script" >> "$_log" 2>&1 < /dev/null & )
  else
    log "Warning: setsid not found; falling back to nohup (process may not survive shell exit in containers)"
    ( nohup bash "$_script" >> "$_log" 2>&1 < /dev/null & )
  fi
  disown 2>/dev/null || true
  for _i in $(seq 1 20); do
    [ -s "$_pidfile" ] && break
    sleep 0.5
  done
  _pid="$(tr -d '[:space:]' < "$_pidfile" 2>/dev/null || true)"
  if [ -z "$_pid" ] || ! kill -0 "$_pid" 2>/dev/null; then
    return 1
  fi
  _sid="$(proc_sid "$_pid")"
  # 无 setsid 的机器（macOS/BSD）只能靠 nohup 存活，与本脚本同会话是既定事实而非故障：
  # 此时报「still in the installer session」只会把一次成功启动说成危险，故不判定。
  if [ -n "$_has_setsid" ] && [ -n "$_self_sid" ] && [ "$_sid" = "$_self_sid" ]; then
    log "Warning: worker pid $_pid is still in the installer session (sid=$_sid); it may die when this shell exits"
    log "         Manual fix: setsid bash $START_SCRIPT > $INSTALL_DIR/data/daemon.log 2>&1 &"
    printf '%s\n' "$_pid"
    return 2
  fi
  printf '%s\n' "$_pid"
  return 0
}

# ===== 5.9 hermes 模型配置对齐校验（Issue #2545 + Issue #4526：非阻断软门）=====
# Issue #2545：config.yaml 模型名不在 key 所属网关可用列表会让 chat 404；
# Issue #4526：把该检查接成「安装失败」是错的——配置漂移不该否决整机代码升级
# （实测一台 worker 因此停版 3 天、69 次重试）。本段语义：
#   - 模型名不对齐 → WARN + 继续安装（对齐 Windows install-worker.ps1 的 #3874 软门）；
#     结论落 $CFG_DIR/model_gate_failures，由 worker 注册上报
#     agent_runtimes.model_alignment（平台可查询），真正拦截在引擎接活/探活侧；
#   - 逃生门 GRAPE_MODEL_CHECK_DISABLED=1 → 模块显式打印「模型检查已跳过（人工指定）」；
#   - 网关不可达 → 模块降级告警（exit 0），不误伤离线安装；
#   - 无 config.yaml（本机不用 hermes）→ 跳过。
# ⚠️ 任何分支都不得 fail/中止：fail() 不回滚备份，中止会留下「新代码已解压 + 旧进程在跑」
# 的混合态（Spec 硬约束）。本段位置仍在「杀旧起新」之前——软门不让旧进程承担风险。
MODEL_GATE_STATE_FILE="$CFG_DIR/model_gate_failures"
# C 档兜底：同一原因连续 N 次不对齐 → 显式告警（放行本就是默认行为，告警给平台/运维取证）。
# N=3 的来源：Issue #4526「期望改动 C」明确「同一 worker 因同一原因连续失败 N 次（建议 3）
# 后放行安装并保留显式告警」，验收标准 6 亦以「连续第 3 次」为断言口径；服务端
# model_alignment.CONSECUTIVE_FAILURE_ALERT_THRESHOLD 与之同值，改一处必须同步另一处
# （tests/test_worker_install_model_gate_2545.py 断言本字面量）。
MODEL_GATE_ALERT_THRESHOLD=3

# Issue #4526 复审 Required：从 ENV_FILE 读布尔开关的取值（安装期不 source 该文件）。
# 模板行是 `# GRAPE_MODEL_CHECK_DISABLED=1  # emergency: skip ...`，人工启用时通常只去掉
# 行首 `# `，行内注释会跟着取值一起进来 → `_is_truthy("1#emergency:skip...")` 不成立，
# 逃生门在安装期静默失效（worker 进程 source 该文件时却正常，两口径分裂）。
# 故：① 允许 `export KEY=` 前缀；② 取最后一个赋值；③ 先剥 `#` 起的行内注释，
# 再剥引号/空白/CR（CRLF 的 runtime.env）。
read_env_flag() {
  _ref_key="$1"
  _ref_file="$2"
  [ -f "$_ref_file" ] || return 0
  sed -n -e "s/^[[:space:]]*export[[:space:]][[:space:]]*${_ref_key}=//p" \
         -e "s/^[[:space:]]*${_ref_key}=//p" "$_ref_file" 2>/dev/null \
    | tail -1 \
    | sed -e 's/#.*$//' \
    | tr -d "\"' \t\r" || true
}

hermes_model_gate() {
  _hg_home="${HERMES_HOME:-$HOME/.hermes}"
  _hg_state="${MODEL_GATE_STATE_FILE:-$CFG_DIR/model_gate_failures}"
  _hg_threshold="${MODEL_GATE_ALERT_THRESHOLD:-3}"
  if [ ! -f "$_hg_home/config.yaml" ]; then
    log "No hermes config found ($_hg_home/config.yaml), skipping model validation"
    rm -f "$_hg_state" 2>/dev/null || true
    return 0
  fi
  log "Validating hermes model config against gateway /v1/models ($_hg_home/config.yaml, Issue #2545)..."
  log "  Scope: this check only affects the hermes engine -- other engines on this machine and this worker's code upgrade are NOT affected (Issue #4526)"
  _hg_out="$(mktemp)"
  _hg_rc=0
  ( cd "$INSTALL_DIR" && "$VENV/bin/python" -m src.domains.runtime.engine.engine_model --check --hermes-home "$_hg_home" ) >"$_hg_out" 2>&1 || _hg_rc=$?
  while IFS= read -r _hg_line; do log "  $_hg_line"; done < "$_hg_out"
  if [ "$_hg_rc" -eq 0 ]; then
    if grep -qF "模型检查已跳过（人工指定）" "$_hg_out" 2>/dev/null; then
      log "hermes model config validation SKIPPED by GRAPE_MODEL_CHECK_DISABLED (explicit escape hatch, Issue #4526)"
      printf '0\tskipped\tGRAPE_MODEL_CHECK_DISABLED\n' > "$_hg_state" 2>/dev/null || true
    elif grep -qi 'unreachable\|response unusable\|nothing to validate' "$_hg_out" 2>/dev/null; then
      log "hermes model config validation DEGRADED (gateway unreachable/unusable) -- install continues; re-run the self-check when the network is back"
      printf '0\tunreachable\tgateway-unreachable\n' > "$_hg_state" 2>/dev/null || true
    else
      log "hermes model config validation passed (models aligned with gateway /v1/models)"
      rm -f "$_hg_state" 2>/dev/null || true
    fi
  else
    # B 档：WARN 且继续（绝不 fail，避免混合态与每小时死循环重试）
    _hg_reason="$(grep -m1 'missing from gateway:' "$_hg_out" 2>/dev/null | sed -e 's/.*missing from gateway:[[:space:]]*//' -e 's/[[:space:]]*$//' | cut -c1-120 || true)"
    [ -n "$_hg_reason" ] || _hg_reason="unknown"
    _hg_streak=0
    _hg_prev=""
    if [ -f "$_hg_state" ]; then
      IFS=$'\t' read -r _hg_streak _hg_prev _hg_tail < "$_hg_state" 2>/dev/null || true
    fi
    case "$_hg_streak" in ''|*[!0-9]*) _hg_streak=0 ;; esac
    if [ "$_hg_streak" -gt 0 ] && [ "$_hg_prev" = "$_hg_reason" ]; then
      _hg_streak=$((_hg_streak + 1))
    else
      _hg_streak=1
    fi
    printf '%s\t%s\t%s\n' "$_hg_streak" "$_hg_reason" "misaligned" > "$_hg_state" 2>/dev/null || true
    log "Warning: hermes model config validation FAILED: configured model name(s) not in the gateway /v1/models list (non-blocking, install continues; hermes engine only; emergency bypass: GRAPE_MODEL_CHECK_DISABLED=1; see $INSTALL_DIR/docs/deployment/model-gateway-alignment.md)"
    if [ "$_hg_streak" -ge "$_hg_threshold" ]; then
      log "[model-gate] ALERT: hermes model misalignment repeated $_hg_streak consecutive installs (missing: $_hg_reason) -- this round is bypassed by design (Issue #4526 B tier); platform records model_alignment=misaligned (Engines view). Fix config.yaml: model.default / model_aliases / custom_providers."
    fi
  fi
  rm -f "$_hg_out" 2>/dev/null || true
  return 0
}

# Issue #4526（A 档）：安装期 shell 没有 source runtime.env（只有 worker 进程会），
# 已写进 runtime.env 的逃生门此前对安装期无效。这里显式抬进本次安装环境。
# 取值统一走 read_env_flag（剥行内注释），否则模板行启用后得到 `1#emergency:...`
# → 非 truthy → 逃生门静默失效（复审 Required）。
if [ -z "${GRAPE_MODEL_CHECK_DISABLED:-}" ] && [ -f "$ENV_FILE" ]; then
  _hg_disabled="$(read_env_flag GRAPE_MODEL_CHECK_DISABLED "$ENV_FILE")"
  if [ -n "$_hg_disabled" ]; then
    export GRAPE_MODEL_CHECK_DISABLED="$_hg_disabled"
    log "Model check escape hatch picked up from $ENV_FILE (GRAPE_MODEL_CHECK_DISABLED=$_hg_disabled)"
  fi
  unset _hg_disabled
fi
hermes_model_gate || log "Warning: model gate internal error (ignored, install continues; see Issue #4526)"
_lock_store_check || log "Warning: lock store health check internal error (ignored, install continues)"

_db_schema_check || fail "Worker runtime database schema self-check failed (missing or drifted distributed_locks / branch_guard_state); install/upgrade aborted before stopping the old worker, see the recovery fix above"
pwsh_unit_path_suffix() {
  local _home="${PWSH_HOME:-/opt/pwsh}"
  [ -d "$_home" ] || return 0
  printf ':%s' "$_home"
}
provision_pwsh_toolchain() {
  local _home="${PWSH_HOME:-/opt/pwsh}"
  local _link="${PWSH_LINK:-/usr/local/bin/pwsh}"
  [ -x "$_home/pwsh" ] || return 0
  if ln -sf "$_home/pwsh" "$_link" 2>/dev/null; then
    log "Linked $_link -> $_home/pwsh (pwsh toolchain; PATH baseline injection still primary)"
  else
    log "Warning: cannot link $_link -> $_home/pwsh (best-effort: non-root or read-only fs; PATH baseline injection still applies)"
  fi
  return 0
}
provision_pwsh_toolchain

# ===== 6. 生成启动脚本并启动（Issue #3418：只作用于本实例）=====
# _has_systemd 已在第 0 节定义（容器环境 PID 1 非 systemd → root 也回退 nohup）。
# 跨实例互斥：同机其他安装目录已登记同一 unit → fail-fast，不动它的进程/unit。
registry_guard

# #2789 boot marker begin
# 本次启动的日志起点：升级/重装时 worker.log 里还有上一轮的行，末尾判定必须只看
# 本次启动之后的新行（worker.log 记字节偏移，journal 记启动时间戳）。
_BOOT_STAMP="$(date '+%Y-%m-%d %H:%M:%S')"
_LOG_OFFSET=$( { wc -c < "$INSTALL_DIR/data/worker.log"; } 2>/dev/null || true )
_LOG_OFFSET="${_LOG_OFFSET// /}"
_LOG_OFFSET="${_LOG_OFFSET:-0}"
_USING_SYSTEMD=""
# #2789 boot marker end

# #2789 engines probe begin
# worker 日志来源随启动方式不同：root+systemd 的 unit 没有 StandardOutput，stdout/stderr
# 只进 journal（journalctl -u runtime-agent）；普通用户/容器 nohup 重定向到
# data/worker.log。只 grep worker.log 会让 systemd 模式的 engines=[] 告警永不命中。
_worker_log_has() {
  local _needle="$1"
  if [ -n "${_USING_SYSTEMD:-}" ]; then
    if journalctl -u runtime-agent --since "$_BOOT_STAMP" --no-pager 2>/dev/null \
        | grep -c -- "$_needle" >/dev/null; then
      return 0
    fi
  fi
  if [ -f "$INSTALL_DIR/data/worker.log" ]; then
    if tail -c "+$((_LOG_OFFSET + 1))" "$INSTALL_DIR/data/worker.log" 2>/dev/null \
        | grep -c -- "$_needle" >/dev/null; then
      return 0
    fi
  fi
  return 1
}
# #2789 engines probe end

if [ "$ROOT_MODE" = "1" ] && _has_systemd; then
  # ---- root + systemd 可用：systemd 服务（unit 名按实例派生）----
  _USING_SYSTEMD=1
  # 既有同名 unit 不属于本安装目录 → fail-fast，绝不静默覆盖/重启他人的 unit
  if [ -f "$SERVICE_FILE" ] && ! grep -qxF "WorkingDirectory=$INSTALL_DIR" "$SERVICE_FILE" 2>/dev/null; then
    log "!!! $SERVICE_FILE already exists and belongs to another install dir: $(grep -F 'WorkingDirectory=' "$SERVICE_FILE" 2>/dev/null | head -1)"
    fail "systemd unit $SERVICE_NAME is owned by another worker instance; pass --service-name <unique-name> or use a separate --dir"
  fi
  # [spec §6.3] 沙箱 worker: on-failure + 突发限制(心跳 401/403 连续 N=10 自杀后
  # 不被无限拉起成僵尸); 普通 worker 保持 always(现状)
  _RESTART_POLICY="always"
  _START_LIMIT_BURST="0"
  if [ "$CRED_TYPE" = "sandbox" ]; then
    _RESTART_POLICY="on-failure"
    _START_LIMIT_BURST="5"
  fi
  # 配置目录事实键仅自定义目录实例注入。空 Environment= 指令会把此前全部
  # Environment 赋值清空（systemd 语义：Environment= 重置）——默认目录不输出
  # 该指令（变量为空串 → 模板行渲染成空行，systemd 忽略空行）。
  _UNIT_FACT_ENV=""
  if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ]; then
    _UNIT_FACT_ENV="Environment=GRAPE_WORKER_CONFIG_DIR=$CFG_DIR_FACT"
  fi
  cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Grape RuntimeAgent (edge, $DEVICE)
After=network-online.target
Wants=network-online.target
# [spec §6.3] StartLimit 属 [Unit] 段——写在 [Service] 会被 systemd 忽略回落
# 默认 10s/5 次(.17 实证: RestartSec=5 循环 10s 窗口攒不够 5 次 → 212 次不限流)
StartLimitIntervalSec=300
StartLimitBurst=$_START_LIMIT_BURST

[Service]
Type=simple
User=root
WorkingDirectory=$INSTALL_DIR
ExecStart=$VENV/bin/python -m ${WORKER_MODULE}
# [spec §6.3] 沙箱 worker: on-failure + 突发限制——worker 心跳 401/403 连续
# N=5 次自杀退出(凭据吊销防护), 不被无限拉起成僵尸; 普通 worker 保持 always
Restart=$_RESTART_POLICY
RestartSec=5
LimitNOFILE=524288
Environment=PYTHONUNBUFFERED=1
Environment=PATH=$INSTALL_DIR/.venv/bin:$HOME/.local/bin:$HOME/.local/npm-global/bin:$HOME/.local/share/pnpm:/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin$(pwsh_unit_path_suffix)
ExecStartPre=-/bin/sh -c '"$VENV/bin/python" "$INSTALL_DIR/scripts/go_toolchain_probe.py" --dir "\$\${DEVOPS_WORKSPACE_DIR:-\$HOME/grape-workspaces}" 2>&1 | sed "s/^/[go-probe] /"'
ExecStartPre=-$INSTALL_DIR/scripts/pwsh_toolchain_probe.sh
# Issue #4479：systemd 会继承管理器/EnvironmentFile 里的 PYTHONHOME/PYTHONPATH，
# 异版本 PYTHONHOME 让 worker 与 agent 里的 grape 启动即 SRE module mismatch。
# UnsetEnvironment 在 fork 出的进程里移除这些变量（systemd >= 235）。
UnsetEnvironment=PYTHONHOME PYTHONPATH JWT_SECRET
MemoryAccounting=yes
MemoryHigh=70%
MemoryMax=75%
EnvironmentFile=$ENV_FILE
${_UNIT_FACT_ENV}

[Install]
WantedBy=multi-user.target
EOF
  # Issue #1982：已装实例升级时，unit 文件可能保留旧模板（无 LimitNOFILE），
  # 用 drop-in 落地 fd 上限并 daemon-reload；新装/重装同样幂等生效。
  _DROPIN_DIR="/etc/systemd/system/${SERVICE_NAME}.service.d"
  mkdir -p "$_DROPIN_DIR"
  cat > "$_DROPIN_DIR/limit-nofile.conf" <<EOF
[Service]
LimitNOFILE=524288
EOF
  # root 模式 worker 必须显式放行 root 引擎：agent.py 在 geteuid()==0 时以 78/CONFIG
  # 退出（除非 GRAPE_ALLOW_ROOT_ENGINE=1）。本分支的 unit 模板就是 User=root，
  # 也没有 grape 用户可切 —— 不带这一行时新装/重装 worker 会立刻进入
  # auto-restart 死循环（exit 78），心跳一次都发不出，平台上整批引擎掉线
  # （2026-11-16 0002/0003/0004/0005/0006 五台实测，重启计数 5000~9000 次）。
  # 非 root 安装（User=grape）走上面的分支，不需要也不应该带这个放行。
  cat > "$_DROPIN_DIR/30-allow-root.conf" <<EOF
[Service]
Environment=GRAPE_ALLOW_ROOT_ENGINE=1
EOF
  systemctl daemon-reload
  systemctl enable $SERVICE_NAME >/dev/null 2>&1 || true
  # 升级链防 start-limit：刚被 systemd 停过的单元立即 restart 会被 StartLimitBurst 拦截
  systemctl reset-failed $SERVICE_NAME >/dev/null 2>&1 || true
  # 重启前记日志水位：后面的 worker.log 兜底判据只认本次重启之后写入的注册行，
  # 否则同 unit 历史行会让「重启没成功」被读成「已注册」。
  _log_start_sd="$(log_line_watermark "$INSTALL_DIR/data/worker.log")"
  systemctl restart $SERVICE_NAME || { restore_upgrade_backup systemd start_failed || true; fail "New agent failed to start (rollback attempted); check journalctl -u $SERVICE_NAME"; }
  _reg_t0="$(date +%s)"
  # 启动验证 + 失败回滚（2026-10-14 五台 worker 心跳全断事故补齐）：
  # `systemctl restart` 对 Type=simple 单元在进程 spawn 即返回成功，agent 随后
  # 崩溃（如 import 失败）它感知不到——nohup 分支自 2026-10-08 起有 3s+30s
  # 注册验证，systemd 分支此前缺失，导致坏包升级后 systemd 无限重启 6 小时。
  # 现验证两件事：3s 后单元仍 active（非 auto-restart 僵尸循环）且 journal
  # 无 Traceback；30s 内日志出现 registered。任一失败 → 回滚旧代码重启。
  sleep 3
  _unit_state="$(systemctl show $SERVICE_NAME --property=ActiveState --value 2>/dev/null || true)"
  _unit_sub="$(systemctl show $SERVICE_NAME --property=SubState --value 2>/dev/null || true)"
  if [ "$_unit_state" != "active" ] || [ "$_unit_sub" = "auto-restart" ] \
     || journalctl -u $SERVICE_NAME --since "-10 seconds" --no-pager 2>/dev/null | grep -c "Traceback" >/dev/null; then
    restore_upgrade_backup systemd start_failed || true
    fail "New agent crashed on startup (active=$_unit_state sub=$_unit_sub, rollback attempted); logs: journalctl -u $SERVICE_NAME"
  fi
  _reg_ok=""
  _reg_early_fail=""
  _reg_miss=0
  # [沙箱 worker 注册窗口 2026-11-04] 30s 对沙箱 worker 不够：cloud_worker 启动先做
  # 全量模板探测（逐模板建箱+kill，每箱 20-40s，4 模板 ~2min）探测完才打
  # `cloud_worker registered`——-27 实测 30s 假超时→回滚旧代码（旧代码注册序在探测前）。
  # 沙箱模式窗口扩到 240s（探测最坏 ~3min）；普通 worker 探针同样先于注册行：
  # 7 引擎实测探针序列 ~50s（单 hermes 20.5s）——30s 假超时误回滚（2026-12-16
  # worker-install-e2e B 档实测），普通档扩到 90s。
  _reg_wait_seconds="$(reg_wait_seconds)"
  _reg_timeout_loops="$((_reg_wait_seconds / 3))"
  # 限域判活复用父 shell 预热的候选表（venv 就绪后自报一次，命令替换子 shell 继承缓存）
  # [验证修复 2026-10-30 v3] v2 锚定 ExecMainStartTimestamp 仍误判一次(实例 22)——
  # restart 后属性填充有延迟, 轮询首刻取到空值 → 走回退旧相对窗口(已知会 miss)。
  # v3: 每轮重新取 start_ts(空则该轮等属性稳定), 且回退窗口改为宽窗口(-15min,
  # 全新安装场景不存在历史注册行误命中——上一实例是不同 SERVICE_NAME)。
  for _i in $(seq 1 $_reg_timeout_loops); do
    _start_ts="$(systemctl show $SERVICE_NAME --property=ExecMainStartTimestamp --value 2>/dev/null || true)"
    if [ -n "$_start_ts" ]; then
      # [start_ts 偏晚漏洞修复 2026-11-05] 实例 52 实测：restart 返回→属性填充延迟使
      # start_ts 晚于实际启动 1-2s，--since 过滤静默切掉注册行（240s 全空→误回滚健康
      # 新版）。锚点回拨 2s 覆盖该延迟；解析不出时间（非 systemd 时间格式）→ 本轮跳过
      # 锚定判据，交下方宽窗 + 存活双条件，不猜锚点。
      _since_ts="$(date -d "$_start_ts -2 seconds" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || true)"
      if [ -n "$_since_ts" ] \
         && journalctl -u $SERVICE_NAME --since "$_since_ts" --no-pager 2>/dev/null | grep -c "$REGISTER_LOG" >/dev/null; then
        _reg_ok=1; break
      fi
    fi
    # [start_ts 偏晚漏洞修复 2026-11-05] 实例 52 实测：restart 返回→属性填充延迟使
    # start_ts 晚于实际注册时刻 1-2s，--since 过滤静默切掉注册行（240s 全空→误回滚
    # 健康新版，"no backup"报错吓人）。宽窗口兜底从 else 分支改为**每轮必查**：
    # grep 计数 ≥1 且 worker 进程活着即算注册成功（旧实例的历史注册行由
    # "限域杀旧+restart"语义排除——restart 后同 unit 历史行仍在，故这里必须
    # 双条件：宽窗口有注册行 && 当前进程 cmd 命中本实例解释器模式）。
    if journalctl -u $SERVICE_NAME --since "-15 min" --no-pager 2>/dev/null | grep -c "$REGISTER_LOG" >/dev/null; then
      if [ -n "$(own_agent_pids)" ]; then
        _reg_ok=1; break
      fi
    fi
    # 第三查：worker.log 只认重启之后新写入的行（_log_start_sd 为重启前水位）。
    # systemd 部署的 unit 无 StandardOutput，日志只进 journal，该文件通常不存在——
    # 不存在即不参与判定（不是「恒空兜底」），缺失事实写进回滚证据。
    if [ -f "$INSTALL_DIR/data/worker.log" ] \
       && tail -n "+$((_log_start_sd + 1))" "$INSTALL_DIR/data/worker.log" 2>/dev/null | grep -c "$REGISTER_LOG" >/dev/null; then
      _reg_ok=1; break
    fi
    if [ -n "${_since_ts:-}" ] \
       && journalctl -u $SERVICE_NAME --since "$_since_ts" --no-pager 2>/dev/null | grep -cE "Traceback \(most recent call last\)|CRITICAL: Worker crashed" >/dev/null; then
      _reg_early_fail="start_failed"; break
    fi
    if [ -n "$(own_agent_pids)" ]; then
      _reg_miss=0
    else
      _reg_miss=$((_reg_miss + 1))
      _unit_state_now="$(systemctl show $SERVICE_NAME --property=ActiveState --value 2>/dev/null || true)"
      _unit_sub_now="$(systemctl show $SERVICE_NAME --property=SubState --value 2>/dev/null || true)"
      if [ "$_unit_sub_now" = "auto-restart" ] || [ "$_unit_state_now" = "failed" ] || [ "$_reg_miss" -ge 3 ]; then
        _reg_early_fail="process_failed"; break
      fi
    fi
    sleep 3
  done
  if [ -n "$_reg_ok" ]; then
    _main_pid="$(systemctl show "$SERVICE_NAME" --property=MainPID --value 2>/dev/null || true)"
    registry_register "${_main_pid:-}"
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    log "Started via systemd and registered ($SERVICE_NAME, pid ${_main_pid:-unknown}, elapsed ${_reg_elapsed}s, window ${_reg_wait_seconds}s)"
  elif [ -n "$_reg_early_fail" ]; then
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    if restore_upgrade_backup systemd "$_reg_early_fail"; then
      log "New agent $(rollback_reason_label "$_reg_early_fail") after ${_reg_elapsed}s (window ${_reg_wait_seconds}s) -- rolled back to old version"
    else
      log "New agent $(rollback_reason_label "$_reg_early_fail") after ${_reg_elapsed}s and rollback failed, worker state abnormal; manual check: journalctl -u $SERVICE_NAME"
    fi
  else
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    # 回滚前把三查各自的原始判定落下来：只有一行 timed out 时无法判断是哪一查失效。
    _ev_since=""
    if [ -n "${_start_ts:-}" ]; then
      _ev_since="$(date -d "${_start_ts} -2 seconds" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || true)"
    fi
    _ev_j_anchored=0
    if [ -n "$_ev_since" ]; then
      _ev_j_anchored="$(journalctl -u $SERVICE_NAME --since "$_ev_since" --no-pager 2>/dev/null | grep -c "$REGISTER_LOG" || true)"
    fi
    _ev_j_wide="$(journalctl -u $SERVICE_NAME --since "-15 min" --no-pager 2>/dev/null | grep -c "$REGISTER_LOG" || true)"
    _ev_pids="$(own_agent_pids | tr '\n' ' ' || true)"
    _ev_pids="${_ev_pids% }"
    if [ -f "$INSTALL_DIR/data/worker.log" ]; then
      _ev_log_hits="$(tail -n "+$((_log_start_sd + 1))" "$INSTALL_DIR/data/worker.log" 2>/dev/null | grep -c "$REGISTER_LOG" || true)"
      _ev_log="present (watermark=$_log_start_sd, new registered lines=$_ev_log_hits)"
    else
      _ev_log="absent (systemd unit writes to journal, not worker.log)"
    fi
    log_registration_evidence "New agent registration timed out after ${_reg_wait_seconds}s (${_reg_timeout_loops} polls, elapsed ${_reg_elapsed}s); three-check evidence before rollback:"
    log_registration_evidence "  journal anchored: start_ts='${_start_ts:-<empty>}' since='${_ev_since:-<unparsed, anchored check skipped>}' hits=$_ev_j_anchored"
    log_registration_evidence "  journal wide(-15 min): hits=$_ev_j_wide marker='$REGISTER_LOG'"
    log_registration_evidence "  live agent (own_agent_pids): pids='${_ev_pids:-<none>}'"
    log_registration_evidence "  worker.log: $_ev_log"
    if restore_upgrade_backup systemd registration_timeout; then
      log "New agent registration timed out after ${_reg_wait_seconds}s (elapsed ${_reg_elapsed}s) -- rolled back to old version (new version may not reach the master)"
    else
      log "New agent registration timed out after ${_reg_wait_seconds}s and rollback failed, worker state abnormal; manual check: journalctl -u $SERVICE_NAME"
    fi
  fi
else
  # ---- 普通用户 或 容器环境（无 systemd）：nohup/setsid 后台启动 ----
  if [ "$ROOT_MODE" = "1" ] && ! _has_systemd; then
    log "Root mode but systemd unavailable (container?), falling back to nohup/setsid"
    # 容器内 root 也需要 start-worker.sh，路径用 INSTALL_DIR 而非 /opt/grape 硬编码
    START_SCRIPT="$INSTALL_DIR/start-worker.sh"
  fi
  _FACT_EXPORT_LINE=""
  if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ]; then
    _FACT_EXPORT_LINE="export GRAPE_WORKER_CONFIG_DIR=\"$CFG_DIR_FACT\""
  fi
  cat > "$START_SCRIPT" <<EOF
#!/usr/bin/env bash
# Grape Worker 启动脚本（由 install-worker.sh 生成，支持崩溃自动重启）
# daemon 模式：worker 崩溃后自动重启，间隔 5s，最多 10 次/小时

SCRIPT_DIR="\$(cd "\$(dirname "\$0")" && pwd)"
MAX_RESTARTS=10
RESTART_WINDOW=3600
RESTART_DELAY=5

# Issue #4758：只注入 GRAPE_AUTH_FILE 时，启动阶段归一导出 GRAPE_SESSION_TOKEN，
# 使 grape CLI 与技能 Prerequisites 口径一致。显式 token 优先；文件不可读/为空 → 明确
# 报错并非零退出。不回显 token。
# 口径（D14）：仅 ASCII 空白（space/tab/CR/LF/VT/FF）视为空白，经 LC_ALL=C tr 处理
# （locale 无关）；Unicode 空白（如 NBSP）保留为显式 token，与 repo 版/Python/ps1/shim 一致。
if [ -f "$ENV_FILE" ]; then
  set -a; . "$ENV_FILE"; set +a
fi
_grape_explicit_tok="\$(printf %s "\${GRAPE_SESSION_TOKEN:-}" | LC_ALL=C tr -d '[:space:]')"
if [ -z "\$_grape_explicit_tok" ]; then
  unset GRAPE_SESSION_TOKEN
fi
if [ -z "\$_grape_explicit_tok" ] && [ -n "\${GRAPE_AUTH_FILE:-}" ]; then
  if [ ! -f "\$GRAPE_AUTH_FILE" ]; then
    echo "[start-worker] ERROR: GRAPE_AUTH_FILE is not readable: \$GRAPE_AUTH_FILE (export GRAPE_SESSION_TOKEN or fix the credential file)" >&2
    exit 1
  fi
  _grape_auth_tok="\$(cat "\$GRAPE_AUTH_FILE" 2>/dev/null | LC_ALL=C tr -d '[:space:]')"
  if [ -z "\$_grape_auth_tok" ]; then
    echo "[start-worker] ERROR: GRAPE_AUTH_FILE is empty: \$GRAPE_AUTH_FILE (export GRAPE_SESSION_TOKEN or fix the credential file)" >&2
    exit 1
  fi
  export GRAPE_SESSION_TOKEN="\$_grape_auth_tok"
  unset _grape_auth_tok
fi
unset _grape_explicit_tok

if [ "\$1" != "--no-daemon" ]; then
  echo \$\$ > "$INSTALL_DIR/data/worker.pid"
  RESTART_COUNT=0
  WINDOW_START=\$(date +%s)
  while true; do
    echo "[\$(date '+%Y-%m-%d %H:%M:%S')] Starting worker (attempt \$((RESTART_COUNT + 1)))..."
    "\$0" --no-daemon &
    WORKER_PID=\$!
    echo \$WORKER_PID > "$INSTALL_DIR/data/worker.agent.pid"
    wait \$WORKER_PID
    EXIT_CODE=\$?
    NOW=\$(date +%s)
    ELAPSED=\$((NOW - WINDOW_START))
    if [ \$ELAPSED -gt \$RESTART_WINDOW ]; then
      RESTART_COUNT=0
      WINDOW_START=\$NOW
    fi
    RESTART_COUNT=\$((RESTART_COUNT + 1))
    if [ \$RESTART_COUNT -ge \$MAX_RESTARTS ]; then
      echo "[\$(date '+%Y-%m-%d %H:%M:%S')] CRITICAL: Worker crashed \$RESTART_COUNT times, stopping daemon."
      exit 1
    fi
    echo "[\$(date '+%Y-%m-%d %H:%M:%S')] Worker exited (code=\$EXIT_CODE), restarting in \${RESTART_DELAY}s... (\$RESTART_COUNT/\$MAX_RESTARTS)"
    sleep \$RESTART_DELAY
  done
  exit 0
fi

cd "$INSTALL_DIR"
unset PYTHONPATH
# Issue #4479：异版本 PYTHONHOME 会让 venv 解释器加载错标准库（SRE module mismatch）。
unset PYTHONHOME
_GRAPE_CLI_PROBE_TIMEOUT_S="\${GRAPE_CLI_PROBE_TIMEOUT_S:-10}"
_grape_cli_entry_venv() {
  local _dir=""
  [ -n "\$1" ] || return 1
  _dir="\$(cd "\$(dirname "\$1")" 2>/dev/null && pwd)" || return 1
  _dir="\$(cd "\$_dir/.." 2>/dev/null && pwd)" || return 1
  printf '%s\n' "\$_dir"
}
_grape_cli_module_ok() {
  local _py="\$1/bin/python"
  [ -n "\$1" ] || return 1
  [ -x "\$_py" ] || return 0
  ( unset PYTHONHOME PYTHONPATH; "\$_py" -c 'import grape_cli' >/dev/null 2>&1 )
}
_grape_cli_entry_ok() {
  local _bin="\$1" _out="" _rc=0 _venv=""
  [ -n "\$_bin" ] && [ -x "\$_bin" ] || return 1
  if command -v timeout >/dev/null 2>&1; then
    _out="\$(timeout "\$_GRAPE_CLI_PROBE_TIMEOUT_S" "\$_bin" --version 2>&1)" || _rc=\$?
  else
    _out="\$("\$_bin" --version 2>&1)" || _rc=\$?
  fi
  [ "\$_rc" -eq 0 ] || return 1
  case "\$_out" in
    *"No module named 'grape_cli'"*|*'No module named "grape_cli"'*|*"No module named grape_cli"*) return 1 ;;
  esac
  _venv="\$(_grape_cli_entry_venv "\$_bin")" || return 1
  _grape_cli_module_ok "\$_venv"
}
_LOCAL_GRAPE_BIN="$INSTALL_DIR/.venv/bin/grape"
_BASE_PATH="$INSTALL_DIR/.venv/bin:\$HOME/.opencode/bin:\$HOME/.local/bin:\$HOME/.local/npm-global/bin:\$HOME/.local/share/pnpm:/usr/local/go/bin"
if [ -e "\$_LOCAL_GRAPE_BIN" ] && ! _grape_cli_entry_ok "\$_LOCAL_GRAPE_BIN"; then
  echo "[start-worker] warning: grape CLI self-check failed at \$_LOCAL_GRAPE_BIN (entry/module mismatch); continuing without auto-repair" >&2
fi
export PATH="\$_BASE_PATH:\$PATH"
# 容器/无 systemd 的 root 回退路径同样会撞 agent.py 的 root 引擎守卫（exit 78）：
# 按 euid 放行；非 root 安装不受影响（守卫只在 root 下生效）。
if [ "\$(id -u)" = "0" ]; then export GRAPE_ALLOW_ROOT_ENGINE=1; fi
# 配置目录事实键：start-worker.sh 路径同样注入（读侧只消费不推导；仅自定义
# 目录实例——模板脚本本就位于安装目录内，读侧脚本位置派生口径同效，双保险）。
${_FACT_EXPORT_LINE}
# Issue #4758：runtime.env 已在脚本头部（凭据归一之前）加载，此处不再二次 source，
# 避免空 GRAPE_SESSION_TOKEN= 行覆盖归一导出的 token（与 repo 版 start-worker.sh 同序）。
unset JWT_SECRET
if [ -d "\${PWSH_HOME:-/opt/pwsh}" ]; then
  export PATH="\$PATH:\${PWSH_HOME:-/opt/pwsh}"
fi
if [ -f "$INSTALL_DIR/scripts/pwsh_toolchain_probe.sh" ]; then
  . "$INSTALL_DIR/scripts/pwsh_toolchain_probe.sh"
  pwsh_toolchain_probe
fi
# Issue #5370：每次启动自愈 codearts 安装器 wrapper 的 KERNEL_DATA_DIR 行
# （codearts 重装/镜像重建会覆盖为无条件 export）。单一实现：
# scripts/codearts_cli_data_provision.sh（与 systemd ExecStartPre 同源）。
if [ -f "$INSTALL_DIR/scripts/codearts_cli_data_provision.sh" ]; then
  . "$INSTALL_DIR/scripts/codearts_cli_data_provision.sh"
  provision_codearts_cli_data_default || echo "[start-worker] warning: codearts KERNEL_DATA_DIR provisioning failed (worker still starts)"
fi
if [ -f "$INSTALL_DIR/scripts/go_toolchain_probe.py" ]; then
  "$VENV/bin/python" "$INSTALL_DIR/scripts/go_toolchain_probe.py" --dir "\${DEVOPS_WORKSPACE_DIR:-\$HOME/grape-workspaces}" 2>&1 | sed 's/^/[start-worker] /' || true
fi
exec "$VENV/bin/python" -m ${WORKER_MODULE}
EOF
  chmod +x "$START_SCRIPT"

  # 停掉本实例旧进程（daemon + agent）：unit / PIDFile / 本实例解释器路径 + 模块右边界，
  # 三条限域都只覆盖本安装目录——同机其他 worker（不同 VENV、不同入口模块、
  # 普通/沙箱混跑）不受影响；也不再需要按进程名扫 start-worker.sh。
  # 停旧进程前采样两样东西（都必须在新进程启动之前）：
  #   * PID 快照：判活只认启动后新增的 PID，否则旧实例忽略 SIGTERM 慢退出时会被判成功；
  #   * 日志水位：注册判据只认水位之后的行。若在启动后（哪怕判活窗口之后）采样，新 worker
  #     在窗口内写下的注册行会被当成历史行，永远读不到 → 健康新版被误判未注册并回滚。
  # set -euo pipefail 下 pgrep 无匹配返回 1 → 管道失败 → 赋值失败 → 整个脚本在"启动前一行"
  # 静默中止（2026-11-21 容器实例实测：日志停在 hermes 模型校验之后，什么都不打印，
  # worker 未启动，用户只能手动 setsid 起）。own_agent_pids 内已吃掉无匹配的退出码。
  _pids_before=" $(own_agent_pids | tr '\n' ' ')"
  # 限域停止本实例（Issue #3418）：不再用裸模块名 pkill，避免误杀异构 worker
  stop_own_worker
  _log_start="$(log_line_watermark "$INSTALL_DIR/data/worker.log")"
  # 脱离终端启动：显式 bash + setsid --fork，并校验新进程已脱离本安装脚本的会话
  # （容器 `curl | bash` 场景下这是"日志正常但进程已死"的唯一防线，见函数注释）
  _detach_rc=0
  _detach_pid="$(start_background_detached "$START_SCRIPT" "$INSTALL_DIR/data/worker.log")" || _detach_rc=$?
  if [ "$_detach_rc" = "1" ]; then
    log "Warning: background start could not confirm a live daemon (see $INSTALL_DIR/data/worker.log)"
    log "         Manual fix: setsid bash $START_SCRIPT > $INSTALL_DIR/data/daemon.log 2>&1 &"
  elif [ "$_detach_rc" = "2" ]; then
    log "Warning: daemon $_detach_pid did not detach from this shell session (container?)"
  else
    log "Worker daemon started detached (pid ${_detach_pid:-unknown})"
  fi
  # 启动验证 + 失败回滚（2026-10-08）：原逻辑只打一行"启动失败"就继续走完脚本退出，
  # 旧 agent 已被杀、新 agent 没起来 → worker 永久失联无人拉回（k8gtld1 实锤）。
  # 现在验证两件事：进程活着 + 30s 内注册成功（日志出现 registered）。
  # 注册成功才算升级完成；任一失败 → 恢复备份旧代码重启（旧版至少能连上 master）。
  # 判活窗口见文件顶部 _AGENT_START_POLL_*：固定 sleep 3 在慢盘/首装依赖场景会把已经
  # 正常起来的 worker 误判成失败并回滚。只认启动后新增的 PID。
  if ! _alive="$(wait_new_agent_alive "$_pids_before")"; then
    restore_upgrade_backup nohup start_failed || true
    fail "New agent failed to start (rollback attempted); logs: $INSTALL_DIR/data/worker.log"
  fi
  _reg_t0="$(date +%s)"
  # [沙箱 worker 注册窗口 2026-11-04] 同 systemd 分支：沙箱 worker 探测完才注册，30s
  # 不够——扩到 240s；普通 worker 探针先于注册行（7 引擎实测 ~50s），扩到 90s。
  _reg_wait_seconds="$(reg_wait_seconds)"
  _reg_timeout_loops="$((_reg_wait_seconds / 3))"
  # [进度输出 2026-11-05] 静默轮询最长 240s，用户观感=卡住（实例 52 用户实测反馈）。
  # 每 30s 打一行进度点。判据只认水位之后新写入的行（历史注册行不算）。
  _reg_wait_rc=0
  wait_runtime_registered "$INSTALL_DIR/data/worker.log" "$((_log_start + 1))" "$REGISTER_LOG" "$_reg_timeout_loops" "$_alive" || _reg_wait_rc=$?
  if [ "$_reg_wait_rc" = "0" ]; then
    registry_register "$_alive"
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    log "Started in background and registered (pid $_alive, unit $SERVICE_NAME, elapsed ${_reg_elapsed}s, window ${_reg_wait_seconds}s), log: $INSTALL_DIR/data/worker.log"
    _dp="$(tr -d '[:space:]' < "$INSTALL_DIR/data/worker.pid" 2>/dev/null || true)"
    if [ -n "$_dp" ] && ! kill -0 "$_dp" 2>/dev/null; then
      log "Warning: daemon $_dp is gone right after registration (container killed it?)"
      log "         Last lines of $INSTALL_DIR/data/worker.log:"
      tail -n 5 "$INSTALL_DIR/data/worker.log" 2>/dev/null | sed 's/^/           /' || true
      log "         Manual fix: setsid bash $START_SCRIPT > $INSTALL_DIR/data/daemon.log 2>&1 &"
    fi
  elif [ "$_reg_wait_rc" = "1" ]; then
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    if restore_upgrade_backup nohup registration_timeout; then
      log "New agent process alive but not registered after ${_reg_wait_seconds}s (elapsed ${_reg_elapsed}s) -- rolled back (new version may not reach the master, e.g. a 502 window upgrade)"
    else
      log "New agent registration timed out after ${_reg_wait_seconds}s and rollback failed, worker state abnormal; manual check: $INSTALL_DIR/data/worker.log"
    fi
  else
    _reg_reason="start_failed"
    if [ "$_reg_wait_rc" = "2" ]; then
      _reg_reason="process_failed"
    fi
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    if restore_upgrade_backup nohup "$_reg_reason"; then
      log "New agent $(rollback_reason_label "$_reg_reason") (rc=${_reg_wait_rc}) after ${_reg_elapsed}s (window ${_reg_wait_seconds}s) -- rolled back to old version"
    else
      log "New agent $(rollback_reason_label "$_reg_reason") (rc=${_reg_wait_rc}) after ${_reg_elapsed}s and rollback failed, worker state abnormal; manual check: $INSTALL_DIR/data/worker.log"
    fi
  fi
fi

# ===== 7. 完成提示（#499: 引擎安装提示段整段删除——空引擎注册即成功，#471 C1
# 重注册周期自动拾起后续安装的引擎，无需引导用户当场装引擎）=====
if [ "$CRED_TYPE" = "sandbox" ]; then
  log "Sandbox worker install complete! Verify:"
  log "  Check log: $INSTALL_DIR/data/worker.log  -> should show cloud_worker registered + engine list"
  log "  Controller WebUI: runtimes page should show device $DEVICE; sandbox page should list this platform s sandboxes/templates"
  # [spec §7.1-③] 英文服务名提示(装的人当场知道怎么管理服务)
  log "Service installed: $SERVICE_NAME (systemctl status/restart/stop it)"
  log "  state dir: $CFG_DIR"
else
  log "Install complete! Verify registration:"
  log "  Check log: $INSTALL_DIR/data/worker.log  -> should show RuntimeAgent registered (with no engines it is 'registered: []', which is normal)"
  log "  Controller WebUI Workers page should show device $DEVICE"
fi
