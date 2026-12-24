#!/usr/bin/env bash
set -euo pipefail

role="${1:-}"
case "$role" in
    mgmt)    module="src.api.grape_server";          port=38081; mport=39081 ;;
    event)   module="src.api.grape_event_server";    port=38082; mport=39082 ;;
    worker)  module="src.api.grape_worker_server";   port=38083; mport=39083 ;;
    insight) module="src.api.grape_insight_server";  port=38084; mport=39084 ;;
    *) echo "unknown role: ${role:-<empty>}" >&2; exit 2 ;;
esac

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

case "$role" in
    mgmt)         _db_name="grape_mgmt_db";    _db_user="grape_mgmt" ;;
    event|worker) _db_name="grape_runtime_db"; _db_user="grape_runtime" ;;
    insight)      _db_name="grape_insight_db"; _db_user="grape_insight" ;;
esac
export DEVOPS_DB_NAME="$_db_name"
export DEVOPS_DB_USER="$_db_user"
if [ -z "${GRAPE_3DB_ENV:-}" ]; then
    : "${GRAPE_DOMAIN_DB_PASSWORD:?GRAPE_DOMAIN_DB_PASSWORD 未设置：单库模式需显式提供库口令（脚本不再内置默认值）}"
    export DEVOPS_DB_PASSWORD="$GRAPE_DOMAIN_DB_PASSWORD"
else
    export DEVOPS_DB_PASSWORD="${GRAPE_DOMAIN_DB_PASSWORD:-}"
fi

PY="$REPO_ROOT/venv/bin/python"
[ -x "$PY" ] || { echo "missing venv python: $PY" >&2; exit 3; }

export HOME="${HOME:-/home/grape}"
export PATH="$HOME/.local/bin:$HOME/.local/npm-global/bin:$HOME/.local/share/pnpm:$PATH"

_3db_env="${GRAPE_3DB_ENV:-}"
if [ -n "$_3db_env" ]; then
    [ -r "$_3db_env" ] || { echo "GRAPE_3DB_ENV 不可读: $_3db_env" >&2; exit 4; }
    set -a; . "$_3db_env"; set +a
    export GRAPE_DOMAIN_LIB="${GRAPE_DOMAIN_LIB:-1}"
    export DEVOPS_DB_BACKEND=mysql
    case "$role" in
        mgmt)         _dsn="${GRAPE_DSN_MGMT:-}" ;;
        event|worker) _dsn="${GRAPE_DSN_RUNTIME:-}" ;;
        insight)      _dsn="${GRAPE_DSN_INSIGHT:-}" ;;
    esac
    if [ -z "$_dsn" ]; then
        echo "三库模式缺少本角色 DSN（role=$role，检查 $_3db_env 的 GRAPE_DSN_*）" >&2
        exit 5
    fi
    if [ "$role" = "mgmt" ]; then
        export GRAPE_AUTHZ_DSN="${GRAPE_AUTHZ_DSN:-$GRAPE_DSN_MGMT}"
    else
        unset GRAPE_AUTHZ_DSN
    fi
    eval "$("$PY" - "$_dsn" <<'PYEOF'
import shlex
import sys
from urllib.parse import unquote, urlparse

u = urlparse(sys.argv[1])
print("export DEVOPS_DB_HOST=%s" % shlex.quote(u.hostname or "127.0.0.1"))
print("export DEVOPS_DB_PORT=%s" % shlex.quote(str(u.port or 3306)))
print("export DEVOPS_DB_USER=%s" % shlex.quote(unquote(u.username or "")))
print("export DEVOPS_DB_PASSWORD=%s" % shlex.quote(unquote(u.password or "")))
print("export DEVOPS_DB_NAME=%s" % shlex.quote((u.path or "/").lstrip("/").split("?")[0]))
PYEOF
)"
else
    case "$role" in
        mgmt)         _db_name="grape_mgmt_db";    _db_user="grape_mgmt" ;;
        event|worker) _db_name="grape_runtime_db"; _db_user="grape_runtime" ;;
        insight)      _db_name="grape_insight_db"; _db_user="grape_insight" ;;
    esac
    export DEVOPS_DB_NAME="$_db_name"
    export DEVOPS_DB_USER="$_db_user"
    : "${GRAPE_DOMAIN_DB_PASSWORD:?GRAPE_DOMAIN_DB_PASSWORD 未设置：单库分支需要显式提供库口令（不允许内置默认值）}"
    export DEVOPS_DB_PASSWORD="$GRAPE_DOMAIN_DB_PASSWORD"
fi

case "$role" in
    mgmt)    export GRAPE_MIGRATION_OWNER="mgmt" ;;
    event)   export GRAPE_MIGRATION_OWNER="runtime" ;;
    insight) export GRAPE_MIGRATION_OWNER="insight" ;;
    worker)  export GRAPE_MIGRATION_OWNER="" ;;
esac

if [ -z "${GRAPE_GSB_BASE_URL:-}" ]; then
    _ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    if [ -n "${_ip:-}" ]; then
        export GRAPE_GSB_BASE_URL="http://${_ip}:${port}"
    fi
fi

case "$role" in
    worker)  _pool_conn="${DB_POOL_MAX_CONNECTIONS:-48}"; _pool_cache="${DB_POOL_MAX_CACHED:-24}" ;;
    mgmt)    _pool_conn="${DB_POOL_MAX_CONNECTIONS:-16}"; _pool_cache="${DB_POOL_MAX_CACHED:-8}"  ;;
    event)   _pool_conn="${DB_POOL_MAX_CONNECTIONS:-12}"; _pool_cache="${DB_POOL_MAX_CACHED:-6}"  ;;
    insight) _pool_conn="${DB_POOL_MAX_CONNECTIONS:-12}"; _pool_cache="${DB_POOL_MAX_CACHED:-6}"  ;;
esac
export DB_POOL_MAX_CONNECTIONS="$_pool_conn"
export DB_POOL_MAX_CACHED="$_pool_cache"

export METRICS_ADDR="127.0.0.1:${mport}"
export GRAPE_SERVICE_NAME="${role}"
export GRAPE_PROCESS_ROLE="$role"
if [ -n "${GRAPE_OTLP_ENDPOINT:-}" ]; then export GRAPE_OTLP_ENDPOINT; fi
if [ -n "${OTLP_RELAY_TARGET:-}" ]; then export OTLP_RELAY_TARGET; fi
export GRAPE_TRACE_SERVICE="${GRAPE_TRACE_SERVICE:-grape-${role}}"
export GRAPE_TRACE_RATIO="${GRAPE_TRACE_RATIO:-0.5}"
export PYTHONUNBUFFERED=1

if [ "$role" = "worker" ]; then
    if [ -n "${GRAPE_WORKER_PORT:-}" ] && [ "${GRAPE_WORKER_PORT}" != "$port" ]; then
        echo "GRAPE_WORKER_PORT=$GRAPE_WORKER_PORT 与本角色端口事实源 $port 不一致（来源：环境变量/EnvironmentFile）" >&2
        exit 6
    fi
    export GRAPE_WORKER_PORT="$port"
    export GRAPE_HOST="${GRAPE_HOST:-0.0.0.0}"
    export GRAPE_UVICORN_WORKERS="${GRAPE_UVICORN_WORKERS:-1}"
    _codearts_provision="$REPO_ROOT/scripts/codearts_cli_data_provision.sh"
    if [ -f "$_codearts_provision" ]; then
      . "$_codearts_provision"
      provision_codearts_cli_data_default || \
        echo "[grape-systemd-run] warning: codearts KERNEL_DATA_DIR provisioning failed (worker still starts)" >&2
    else
      echo "[grape-systemd-run] warning: codearts_cli_data_provision.sh missing, skip KERNEL_DATA_DIR provisioning" >&2
    fi
    exec "$PY" "$REPO_ROOT/scripts/start-worker.py"
fi
exec "$PY" -m uvicorn "${module}:app" --host 0.0.0.0 --port "$port" --log-level info