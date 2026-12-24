#!/usr/bin/env bash
set -uo pipefail

PORT="${GRAPE_WORKER_PORT:-38082}"
TIMEOUT="${GRAPE_READY_TIMEOUT:-60}"
URL="http://127.0.0.1:${PORT}/readyz"

elapsed=0
while [ "$elapsed" -lt "$TIMEOUT" ]; do
    code="$(curl -s -m 2 -o /dev/null -w '%{http_code}' "$URL" 2>/dev/null || true)"
    if [ "$code" = "200" ]; then
        exit 0
    fi
    sleep 2
    elapsed=$((elapsed + 2))
done

echo "worker readiness not reached in ${TIMEOUT}s ($URL -> ${code:-no-response})" >&2
exit 1