#!/usr/bin/env bash
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT" || exit 1

if [ "$(systemctl is-enabled grape@mgmt.service 2>/dev/null)" = "enabled" ]; then
    echo "[restart] 检测到 systemd 单元 grape@*.service（已 enable），本脚本不再适用。" >&2
    echo "[restart] 请改用: su -c \"systemctl restart grape@mgmt grape@event grape@worker grape@insight\" root" >&2
    exit 3
fi

PY="$REPO_ROOT/venv/bin/python"
LOG_PREFIX="/tmp/grape"

if [ -f "$REPO_ROOT/.env" ]; then
    set -a
    source "$REPO_ROOT/.env"
    set +a
    echo "[restart] loaded .env ($(grep -cve '^\s*$' -e '^\s*#' "$REPO_ROOT/.env") vars)"
fi

stop_old() {
    for port in 38081 38082 38083 38084; do
        pid=$(ss -tlnp 2>/dev/null | awk -v p=":$port" '$4 ~ p {print $NF}' | grep -oP 'pid=\K[0-9]+' | head -1)
        if [ -n "$pid" ]; then
            echo "[restart] killing old PID $pid (port $port)"
            kill "$pid" 2>/dev/null
        fi
    done
    sleep 2
    for port in 38081 38082 38083 38084; do
        pid=$(ss -tlnp 2>/dev/null | awk -v p=":$port" '$4 ~ p {print $NF}' | grep -oP 'pid=\K[0-9]+' | head -1)
        [ -n "$pid" ] && kill -9 "$pid" 2>/dev/null
    done
}

start_one() {
    local role="$1" module="$2" port="$3" metrics_port="$4" log="$5"
    echo "[restart] starting $role on :$port (metrics :$metrics_port)"
    METRICS_ADDR="127.0.0.1:$metrics_port" \
    GRAPE_OTLP_ENDPOINT="${GRAPE_OTLP_ENDPOINT:-http://127.0.0.1:4317}" \
    GRAPE_TRACE_SERVICE="grape-$role" \
    GRAPE_TRACE_RATIO="${GRAPE_TRACE_RATIO:-0.5}" \
        nohup "$PY" -m uvicorn "$module:app" --host 0.0.0.0 --port "$port" --workers 1 \
        >> "${LOG_PREFIX}-${log}.log" 2>&1 &
    echo $! > "/tmp/grape-four-${role}.pid"
}

if ! "$PY" scripts/verify_nginx_upstream.py; then
    echo "[restart] ERROR: 网关 /api/runtime* 上游归属校验未通过（见上），已中止重启。" >&2
    echo "[restart]        可用 GRAPE_NGINX_CONF 指定待检的网关配置；过渡端口用 GRAPE_PROCESS_PORTS。" >&2
    exit 1
fi

stop_old

start_one mgmt    src.api.grape_server 38081 39081 mgmt
start_one event   src.api.grape_event_server 38082 39082 event
start_one worker  src.api.grape_worker_server 38083 39083 worker
start_one insight src.api.grape_insight_server 38084 39084 insight

echo "[restart] waiting for health checks..."
_health_path_for() {
    case "$1" in
        38081|38084) echo "/api/health" ;;
        *)            echo "/health" ;;
    esac
}
ok=0
for _ in $(seq 1 30); do
    up=0
    for port in 38081 38082 38083 38084; do
        curl -s -m 2 "http://127.0.0.1:$port$(_health_path_for "$port")" >/dev/null 2>&1 && up=$((up+1))
    done
    [ "$up" -eq 4 ] && { ok=1; break; }
    sleep 2
done

if [ "$ok" -eq 1 ]; then
    echo "[restart] all 4 processes healthy."
else
    echo "[restart] WARNING: not all processes healthy, check /tmp/grape-*.log"
fi

echo "[restart] metrics endpoints:"
for mport in 39081 39082 39083 39084; do
    status=$(curl -s -m 2 -o /dev/null -w "%{http_code}" "http://127.0.0.1:$mport/metrics")
    echo "  127.0.0.1:$mport/metrics -> $status"
done

if [ "$ok" -eq 1 ]; then
    echo "[restart] chat write-path smoke:"
    if "$PY" scripts/smoke_chat_submit.py --base-url "http://127.0.0.1:38081"; then
        echo "[restart] chat smoke OK"
    else
        rc=$?
        if [ "$rc" -eq 1 ]; then
            echo "[restart] ERROR: chat write-path smoke FAILED（发布闸门判红）"
            exit 1
        fi
        echo "[restart] WARN: chat smoke SKIP（环境不具备，不阻断）"
    fi
fi
