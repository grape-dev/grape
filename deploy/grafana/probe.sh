#!/usr/bin/env bash
set -u

URL="${GRAFANA_URL:-http://127.0.0.1:3000}"
TIMEOUT="${GRAFANA_HEALTH_TIMEOUT:-30}"
AUTH="${GRAFANA_AUTH:-}"
URL="${URL%/}"
START="$(date +%s%3N 2>/dev/null || true)"
if [[ "$START" =~ ^[0-9]{13,}$ ]]; then
  T1="$START"
else
  T1="$(( $(date +%s) * 1000 ))"
fi
BODY="$(mktemp)"
CURL_ARGS=(-sS -m "$TIMEOUT" -o "$BODY" -w '%{http_code}')
if [ -n "$AUTH" ]; then
  CURL_ARGS+=(-u "$AUTH")
fi
CODE="$(curl "${CURL_ARGS[@]}" "$URL/api/health" 2>/dev/null || true)"
[ -n "$CODE" ] || CODE="000"
END="$(date +%s%3N 2>/dev/null || true)"
if [[ "$END" =~ ^[0-9]{13,}$ ]]; then
  T2="$END"
else
  T2="$(( $(date +%s) * 1000 ))"
fi
ELAPSED="$(awk -v s="$T1" -v e="$T2" 'BEGIN{printf "%.3fs", (e-s)/1000}' 2>/dev/null || true)"
[ -n "$ELAPSED" ] || ELAPSED="$(( (T2 - T1) / 1000 ))s"
DB="$(python3 -c 'import json,sys
try:
    d=json.load(open(sys.argv[1]))
    print(d.get("database","") if isinstance(d,dict) else "")
except Exception:
    print("")' "$BODY" 2>/dev/null || true)"
rm -f "$BODY"
if [ "$CODE" != "200" ] || [ "$DB" != "ok" ]; then
  echo "grafana_unreachable url=$URL elapsed=$ELAPSED timeout=${TIMEOUT}s http=$CODE database=${DB:-unknown} degraded=true" >&2
  exit 2
fi
echo "grafana_ok url=$URL elapsed=$ELAPSED http=$CODE database=$DB"
exit 0