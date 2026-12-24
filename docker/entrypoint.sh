#!/usr/bin/env bash
set -euo pipefail

ROLE="${1:-${GRAPE_PROCESS_ROLE:-mgmt}}"

case "$ROLE" in
  mgmt)
    APP="src.api.grape_server:app";  PORT="${GRAPE_PORT:-38081}"
    WORKERS="${GRAPE_WORKERS:-1}"
    ;;
  event)
    APP="src.api.grape_event_server:app"; PORT="${GRAPE_PORT:-38082}"
    WORKERS="${GRAPE_WORKERS:-1}"
    ;;
  worker)
    APP="src.api.grape_worker_server:app"; PORT="${GRAPE_PORT:-38083}"
    WORKERS="${GRAPE_WORKERS:-1}"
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

FORWARDED_IPS="${GRAPE_FORWARDED_ALLOW_IPS:-127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}"

mkdir -p \
  /app/data/workspaces \
  /app/data/chat_files \
  /app/data/issue_attachments \
  /app/data/community_uploads \
  /app/data/logs \
  "${HOME}/.config/opencode" \
  "${HOME}/.cache"

_WRITABLE_DIRS=(/app/data "${HOME}/.config" "${HOME}/.cache")
if [ "$ROLE" = "mgmt" ]; then _WRITABLE_DIRS+=(/app/configs); fi
for _d in "${_WRITABLE_DIRS[@]}"; do
  if [ -d "$_d" ] && [ ! -w "$_d" ]; then
    echo "[entrypoint] $_d is not writable by uid $(id -u); check volume ownership" >&2
    exit 5
  fi
done

if [ "$ROLE" = "mgmt" ] && [ -n "${PUBLIC_BASE_URL:-}" ] \
   && [ ! -f /app/configs/server-config.json ]; then
  _webhook="${PUBLIC_BASE_URL%/}/webhook/gitcode"
  printf '{"server_base_url":"%s","webhook_url":"%s"}\n' "${PUBLIC_BASE_URL%/}" "$_webhook" \
    > /app/configs/server-config.json
  echo "[entrypoint] server-config.json written from PUBLIC_BASE_URL" >&2
fi

exec uvicorn "$APP" \
  --host 0.0.0.0 \
  --port "$PORT" \
  --workers "$WORKERS" \
  --proxy-headers \
  --forwarded-allow-ips "$FORWARDED_IPS" \
  --timeout-graceful-shutdown 30 \
  --no-server-header \
  ${GRAPE_EXTRA_ARGS:-}