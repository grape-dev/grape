#!/usr/bin/env bash
# Grape 容器入口：按进程角色启动对应应用。
#
# 只做启动前的确定性校验。业务侧的降级语义留在应用内，
# 在这里复刻一份会让入口与应用的判断在后续改动中分叉。
#
# 用法：entrypoint.sh {mgmt|event|worker|insight}
# 追加 uvicorn 参数：GRAPE_EXTRA_ARGS="--log-level debug"
set -euo pipefail

ROLE="${1:-${GRAPE_PROCESS_ROLE:-mgmt}}"

case "$ROLE" in
  mgmt)
    APP="src.api.grape_server:app";  PORT="${GRAPE_PORT:-38081}"
    # lifespan 里执行建表迁移、加载账号缓存，并启动 lease sweep、知识同步、
    # patrol、组织派发等周期任务。uvicorn 的每个 worker 各跑一次 lifespan，
    # 多 worker 会让这些任务出现重复实例，因此保持单 worker；吞吐需要时加容器副本，
    # 容器间由网关分流。
    WORKERS="${GRAPE_WORKERS:-1}"
    ;;
  event)
    APP="src.api.grape_event_server:app"; PORT="${GRAPE_PORT:-38082}"
    # Event 进程持有 webhook 收件箱消费与事件 sweeper，多 worker 会让两套循环
    # 争抢同一条队列。扩容由多个 event 容器承担，容器内保持单 worker。
    WORKERS="${GRAPE_WORKERS:-1}"
    ;;
  worker)
    APP="src.api.grape_worker_server:app"; PORT="${GRAPE_PORT:-38083}"
    # Worker 进程内有本机认领器与有界执行池（RUNTIME_MAX_CONCURRENT_TASKS）。
    # uvicorn 多 worker 会让每个子进程各起一套认领器与线程池，同一任务被重复认领；
    # 并发调执行池，不调 uvicorn worker 数。
    WORKERS="${GRAPE_WORKERS:-1}"
    # Issue #7697：Android/Gradle 工具链默认落点，与镜像预置层、compose 注入一致
    export GRADLE_USER_HOME="${GRADLE_USER_HOME:-/opt/gradle-user-home}"
    export ANDROID_HOME="${ANDROID_HOME:-/opt/android-sdk}"
    export ANDROID_SDK_ROOT="${ANDROID_SDK_ROOT:-$ANDROID_HOME}"
    ;;
  insight)
    APP="src.api.grape_insight_server:app"; PORT="${GRAPE_PORT:-38084}"
    WORKERS="${GRAPE_WORKERS:-1}"
    ;;
  *)
    echo "[entrypoint] unknown role: $ROLE (expect mgmt|event|worker|insight)" >&2
    exit 2
    ;;
esac

export GRAPE_PROCESS_ROLE="$ROLE"
export GRAPE_PORT="$PORT"

# 指标端口：每个进程在独立端口暴露 Prometheus 指标，取业务端口 + 1000。
# 绑定 0.0.0.0 而非回环：采集方是编排网络里的另一个容器，经服务名访问时目的地址
# 是容器网络地址，绑回环收不到。指标端口不映射到宿主，对外只经网关的业务端口。
export METRICS_ADDR="${METRICS_ADDR:-0.0.0.0:$((PORT + 1000))}"

if [ -z "${JWT_SECRET:-}" ]; then
  echo "[entrypoint] JWT_SECRET is not set; refusing to start" \
       "(without it every session and worker callback fails verification)" >&2
  exit 3
fi

if [ "${DEVOPS_DB_BACKEND:-mysql}" = "mysql" ] && [ -z "${DEVOPS_DB_HOST:-}" ]; then
  echo "[entrypoint] DEVOPS_DB_BACKEND=mysql but DEVOPS_DB_HOST is empty; refusing to start" >&2
  exit 4
fi

# 跨域信任的代理来源：只信任负载均衡器/网关，不信任任意来源。
# 应用侧 is_loopback() 会读 X-Forwarded-For 判定内网，代理地址放宽到任意来源
# 等于让任何能直连容器的人伪造内网身份，绕过 /metrics 与内部端点。
# 默认只信回环与 RFC1918，部署到别处时用 GRAPE_FORWARDED_ALLOW_IPS 显式覆盖。
FORWARDED_IPS="${GRAPE_FORWARDED_ALLOW_IPS:-127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}"

# 运行期目录在启动时创建。这些目录是应用启动的前提，缺一个就起不来
# （/app/src/api/data 是指向 /app/data 的软链，父目录在卷上、子目录不在就
# FileNotFoundError）。/app/data 是命名卷，卷内容独立于镜像，不能靠镜像层提供。
mkdir -p \
  /app/data/workspaces \
  /app/data/chat_files \
  /app/data/issue_attachments \
  /app/data/community_uploads \
  /app/data/logs \
  "${HOME}/.config/opencode" \
  "${HOME}/.cache"

# 卷属主必须是本用户。Docker 首次创建命名卷时从镜像复制属主，但已存在的卷、
# 或由其它容器创建的卷可能是 root，此时应用写入全部失败（EACCES）。
# 只在本用户可以改属主时处理，否则说明卷由外部管理，交给运维。
# /app/configs 仅 mgmt 需要写（server-config.json）；worker 的 configs 是只读挂载
# （Issue #7417 C5 灰度阶段一），不可写是预期状态，不能据此拒绝启动。
_WRITABLE_DIRS=(/app/data "${HOME}/.config" "${HOME}/.cache")
if [ "$ROLE" = "mgmt" ]; then _WRITABLE_DIRS+=(/app/configs); fi
for _d in "${_WRITABLE_DIRS[@]}"; do
  if [ -d "$_d" ] && [ ! -w "$_d" ]; then
    echo "[entrypoint] $_d is not writable by uid $(id -u); check volume ownership" >&2
    exit 5
  fi
done

# 对外基址写入 configs/server-config.json：应用只从该文件或 DB meta 读取，
# 不识别环境变量。只在 mgmt 上生成——它是唯一对外提供页面与 OAuth 回调的进程；
# 各进程共写同一文件会在卷上互相覆盖。已存在的配置保留运维的修改。
# worker 跳过写盘（configs 只读，Issue #7417 C5 灰度阶段一）。
if [ "$ROLE" = "mgmt" ] && [ -n "${PUBLIC_BASE_URL:-}" ] \
   && [ ! -f /app/configs/server-config.json ]; then
  _webhook="${PUBLIC_BASE_URL%/}/webhook/gitcode"
  printf '{"server_base_url":"%s","webhook_url":"%s"}\n' "${PUBLIC_BASE_URL%/}" "$_webhook" \
    > /app/configs/server-config.json
  echo "[entrypoint] server-config.json written from PUBLIC_BASE_URL" >&2
fi

# Issue #7697：worker 启动时检查 Gradle 8.13 / Android SDK 35 可用性。缺失只告警不阻断启动
# （预检自身快速返回，避免把环境缺失留到构建超时）；非 worker 角色不检查。
if [ "$ROLE" = "worker" ]; then
  _ENTRY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  _ANDROID_CHECK="$_ENTRY_DIR/../scripts/check_gradle_android_env.py"
  if [ -f "$_ANDROID_CHECK" ] && command -v python3 >/dev/null 2>&1; then
    if command -v timeout >/dev/null 2>&1; then
      _ANDROID_PREFLIGHT=(timeout 10 python3 "$_ANDROID_CHECK" --json)
    else
      _ANDROID_PREFLIGHT=(python3 "$_ANDROID_CHECK" --json)
    fi
    if _ANDROID_PREFLIGHT_OUT="$("${_ANDROID_PREFLIGHT[@]}" 2>&1)"; then
      :
    else
      echo "[entrypoint] warning: android toolchain preflight failed: ${_ANDROID_PREFLIGHT_OUT}" >&2
    fi
  fi
fi

# shellcheck disable=SC2086
exec uvicorn "$APP" \
  --host 0.0.0.0 \
  --port "$PORT" \
  --workers "$WORKERS" \
  --proxy-headers \
  --forwarded-allow-ips "$FORWARDED_IPS" \
  --timeout-graceful-shutdown 30 \
  --no-server-header \
  ${GRAPE_EXTRA_ARGS:-}