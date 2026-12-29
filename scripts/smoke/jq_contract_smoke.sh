#!/usr/bin/env bash
set -euo pipefail

ROOT="${GRAPE_APP_ROOT:-/app}"
if [ ! -f "$ROOT/src/domains/runtime/engine/jq_guard.py" ]; then
  ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
fi

JQ_BIN="$(command -v jq 2>/dev/null || true)"
if [ -z "$JQ_BIN" ]; then
  echo "[jq-smoke] jq not found in PATH" >&2
  exit 1
fi
echo "[jq-smoke] which jq: $JQ_BIN"

python3 "$ROOT/src/domains/runtime/engine/jq_guard.py" --contract

SHIM="${HOME}/.local/bin/jq"
if [ -e "$SHIM" ] && [ "$JQ_BIN" = "$SHIM" ]; then
  MAGIC="$(od -An -tx1 -N4 "$JQ_BIN" 2>/dev/null | tr -d ' \n')"
  if [ "$MAGIC" != "7f454c46" ]; then
    echo "[jq-smoke] resolved jq is a script shim, not native binary: $JQ_BIN" >&2
    exit 1
  fi
fi

echo "[jq-smoke] ok"