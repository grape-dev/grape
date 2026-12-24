#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/grape"
DB="$APP_DIR/data/sessions.db"
BACKUP_DIR="/root/backups"

CMD="${1:-}"
ARG="${2:-}"
ARG2="${3:-}"

if [ -z "$CMD" ]; then
  echo "用法: $0 code <commit|branch> | db <backup.db> | db-list | all <backup.db> [commit|branch] | mode <direct|queue_remote>"
  exit 1
fi


require_backup() {
  if [ -z "$ARG" ] || [ ! -f "$ARG" ]; then
    echo "❌ 备份文件不存在: ${ARG:-（空）}"; exit 1
  fi
}

require_local_ref() {
  local ref="${1:-}"
  if [ -z "$ref" ]; then
    echo "❌ 缺少回滚目标（commit 或分支名）"; exit 1
  fi
  if ! git -C "$APP_DIR" cat-file -e "$ref^{commit}" 2>/dev/null; then
    echo "❌ 本地不存在该提交/分支: $ref（不执行 git fetch；若需远端提交请用 deploy 流程注入 token）"
    echo "   本地可用分支: $(git -C "$APP_DIR" branch --format='%(refname:short)' 2>/dev/null | tr '\n' ' ')"
    exit 1
  fi
}

stop_service() {
  systemctl stop grape 2>/dev/null || true
}

start_service() {
  systemctl start grape
  echo "服务已重启。"
}

case "$CMD" in
  db-list)
    echo "=== 可用数据库备份 ==="
    ls -lh "$BACKUP_DIR"/sessions-*.db 2>/dev/null || echo "（无备份）"
    echo "=== 迁移前自动备份（data/backups）==="
    ls -lh "$APP_DIR"/data/backups/*.bak 2>/dev/null || echo "（无自动备份）"
    ;;

  db)
    require_backup
    echo "=== 数据库回滚（仅 DB，代码不变）==="
    echo "⚠️ 注意：代码仍是 new-version2 时，服务启动会再次迁移使此回滚失效。建议改用 all。"
    TS="$(date +%F_%H%M%S)"
    cp -a "$DB" "$BACKUP_DIR/sessions-pre-rollback-${TS}.db"
    echo "已保存当前现场 -> $BACKUP_DIR/sessions-pre-rollback-${TS}.db"
    stop_service
    cp -a "$ARG" "$DB"
    rm -f "$DB-wal" "$DB-shm"
    echo "已还原: $ARG"
    start_service
    echo "请用 verify.sh 校验。"
    ;;

  code)
    require_local_ref "$ARG"
    echo "=== 代码回滚到 $ARG ==="
    stop_service
    git -C "$APP_DIR" checkout "$ARG"
    start_service
    echo "当前分支/提交: $(git -C "$APP_DIR" log --oneline -1)"
    echo "⚠️ 若数据库已是 new-version2 新结构，需同时还原旧 DB（用 all 或 db 命令），否则旧代码可能报错。"
    ;;

  all)
    require_backup
    local_ref="${ARG2:-main}"
    require_local_ref "$local_ref"
    echo "=== 一键回滚：数据库 + 代码（$local_ref）==="
    TS="$(date +%F_%H%M%S)"
    cp -a "$DB" "$BACKUP_DIR/sessions-pre-rollback-${TS}.db"
    echo "已保存当前现场 -> $BACKUP_DIR/sessions-pre-rollback-${TS}.db"
    stop_service
    cp -a "$ARG" "$DB"
    rm -f "$DB-wal" "$DB-shm"
    echo "已还原数据库: $ARG"
    git -C "$APP_DIR" checkout "$local_ref"
    echo "已回退代码: $(git -C "$APP_DIR" log --oneline -1)"
    start_service
    echo "请用 verify.sh 校验。"
    ;;

  mode)
    if [ -z "$ARG" ]; then echo "❌ 缺少 mode"; exit 1; fi
    if [ "$ARG" != "direct" ] && [ "$ARG" != "queue_remote" ]; then
      echo "❌ mode 必须是 direct/queue_remote（queue_local 已废除）"; exit 1
    fi
    echo "=== 切换执行模式 -> $ARG ==="
    DROP="/etc/systemd/system/grape.service.d"
    mkdir -p "$DROP"
    cat > "$DROP/execmode.conf" <<EOF
[Service]
Environment=DEVOPS_EXECUTION_MODE=$ARG
EOF
    systemctl daemon-reload
    systemctl restart grape
    echo "已切到 $ARG。"
    ;;

  *)
    echo "未知命令: $CMD"; exit 1 ;;
esac
