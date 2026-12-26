#!/usr/bin/env bash
set -u

URL="${GRAFANA_URL:-http://127.0.0.1:3000}"
TIMEOUT="${GRAFANA_HEALTH_TIMEOUT:-30}"
AUTH="${GRAFANA_AUTH:-}"
URL="${URL%/}"
START="$(date +%s%3N 2>/dev/null || date +%s)"
BODY="$(mktemp)"
CURL_ARGS=(-sS -m "$TIMEOUT" -o "$BODY" -w '%{http_code}')
if [ -n "$AUTH" ]; then
  CURL_ARGS+=(-u "$AUTH")
fi
CODE="$(curl "${CURL_ARGS[@]}" "$URL/api/health" 2>/dev/null || true)"
[ -n "$CODE" ] || CODE="000"
END="$(date +%s%3N 2>/dev/null || date +%s)"
ELAPSED="$(python3 -c 'import sys; s,e=int(sys.argv[1]),int(sys.argv[2]); print(f"{(e-s)/1000:.3f}s")' "$START" "$END" 2>/dev/null || echo "${START}-${END}")"
DB="$(python3 -c 'import json,sys
try:
    d=json.load(open(sys.argv[1]))
    print(d.get("database","") if isinstance(d,dict) else "")
except Exception:
    print("")' "$BODY" 2>/dev/null || true)"
rm -f "$BODY"
if [ "$CODE" != "200" ] || { [ -n "$DB" ] && [ "$DB" != "ok" ]; }; then
  echo "grafana_unreachable url=$URL elapsed=$ELAPSED timeout=${TIMEOUT}s http=$CODE database=${DB:-unknown} degraded=true" >&2
  exit 2
fi
echo "grafana_ok url=$URL elapsed=$ELAPSED http=$CODE database=${DB:-ok}"
exit 0