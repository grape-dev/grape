#!/usr/bin/env bash
set -uo pipefail

PORT="${GRAPE_WORKER_PORT:-38082}"
DRAIN_SECONDS="${GRAPE_DRAIN_SECONDS:-5}"
URL="http://127.0.0.1:${PORT}/internal/drain"

for _ in $(seq 1 5); do
    if curl -fsS -m 2 -X POST "$URL" >/dev/null 2>&1; then
        break
    fi
    sleep 0.5
done

case "$DRAIN_SECONDS" in
    ''|*[!0-9]*) DRAIN_SECONDS=5 ;;
esac
sleep "$DRAIN_SECONDS"
exit 0