#!/usr/bin/env bash
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/start-worker.sh"
WORKER_DIR="${GRAPE_WORKER_DIR:-$SCRIPT_DIR}"
if [ -z "${GRAPE_WORKER_DIR:-}" ] && [ -f "$SCRIPT_DIR/../quickstart.py" ]; then
  WORKER_DIR="$(dirname "$SCRIPT_DIR")"
fi
PYTHON="${GRAPE_PYTHON:-$WORKER_DIR/.venv/bin/python}"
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
unset PYTHONPATH
unset PYTHONHOME
export PATH="$WORKER_DIR/.venv/bin:$HOME/.local/bin:$HOME/.local/npm-global/bin:$HOME/.local/share/pnpm:$PATH"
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
_CODEARTS_PROVISION="$SCRIPT_DIR/codearts_cli_data_provision.sh"
[ -f "$_CODEARTS_PROVISION" ] || _CODEARTS_PROVISION="$WORKER_DIR/scripts/codearts_cli_data_provision.sh"
if [ -f "$_CODEARTS_PROVISION" ]; then
  . "$_CODEARTS_PROVISION"
  provision_codearts_cli_data_default || \
    echo "[start-worker] warning: codearts KERNEL_DATA_DIR provisioning failed (worker still starts)"
else
  echo "[start-worker] warning: codearts_cli_data_provision.sh missing, skip KERNEL_DATA_DIR provisioning"
fi
exec "$PYTHON" -m src.domains.runtime.engine.agent
