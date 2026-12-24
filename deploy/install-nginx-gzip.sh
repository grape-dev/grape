#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/nginx-gzip.conf"
DST=/etc/nginx/conf.d/grape-gzip.conf

[ -f "$SRC" ] || { echo "[gzip] 缺少 $SRC" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "[gzip] 需要 root（sudo bash $0）" >&2; exit 1; }

if [ -f "$DST" ] && cmp -s "$SRC" "$DST"; then
  echo "[gzip] $DST 已是最新，跳过"
  exit 0
fi

cp "$SRC" "$DST"
echo "[gzip] 已写入 $DST"

if ! nginx -t 2>/tmp/nginx-gzip-test.err; then
  echo "[gzip] nginx -t 失败，回滚：" >&2
  cat /tmp/nginx-gzip-test.err >&2
  rm -f "$DST"
  exit 1
fi

nginx -s reload
echo "[gzip] nginx 已 reload"
echo "[gzip] 自检：curl -s -o /dev/null -D- -H 'Accept-Encoding: gzip' \\"
echo "        http://127.0.0.1:38080/api/ping | grep -i content-encoding"
