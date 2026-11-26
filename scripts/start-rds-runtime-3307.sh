#!/usr/bin/env bash
# 116 runtime MySQL (3307) 标准启动脚本
# 背景：/opt/rds/runtime 的 binlog 曾涨到 23 个 × 1.1G ≈ 21G（占盘 94%），
# 2026-11-26 通过 skip-grant-tables 维护窗口 PURGE 到 3G。为防止再次膨胀，
# 这里把保留期固定在 1 天（86400s）；需要更长回溯时改 RDS_BINLOG_EXPIRE_SECONDS。
# 手动重启（机器重启后）用本脚本，等价于 docs/weekly-11/handoff-2026-11-14.md §5.4。
set -u
RDS_HOME=/opt/rds
DATA=$RDS_HOME/runtime
PORT=3307
EXPIRE=${RDS_BINLOG_EXPIRE_SECONDS:-86400}
mkdir -p "$DATA/files"
if ss -ltn 2>/dev/null | grep -q ":$PORT "; then echo ":$PORT 已在监听，跳过启动"; exit 0; fi
setsid "$RDS_HOME/bin/mysqld8" --no-defaults --user=root --datadir="$DATA" --port=$PORT \
  --bind-address=0.0.0.0 --socket=/tmp/mysql-runtime.sock --mysqlx=0 \
  --pid-file="$DATA/mysqld.pid" --log-error="$DATA/error.log" \
  --secure-file-priv="$DATA/files" --innodb-buffer-pool-size=512M --skip-name-resolve \
  --binlog-expire-logs-seconds="$EXPIRE" --max-connections=500 \
  </dev/null >/dev/null 2>&1 &
for _ in $(seq 1 30); do sleep 1; ss -ltn 2>/dev/null | grep -q ":$PORT " && { echo ":$PORT ready (binlog 保留 ${EXPIRE}s)"; exit 0; }; done
echo "启动失败，看 $DATA/error.log" >&2; exit 1