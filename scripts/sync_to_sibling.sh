#!/usr/bin/env bash
set -euo pipefail

SIBLING="${SIBLING:?需要 SIBLING（兄弟机地址，例如 <sibling-host>）}"
SIBLING_PWD="${SIBLING_PWD:?需要 SIBLING_PWD（兄弟机 root 口令）}"
DST="${DST:-/home/grape/grape-new-version2}"
TENANT_DST="${TENANT_DST:-/home/orgtest/grape-new-version2}"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SSH_OPTS="-o StrictHostKeyChecking=no -o ConnectTimeout=15"

export SSHPASS="$SIBLING_PWD"
_ssh() { sshpass -e ssh $SSH_OPTS "root@$SIBLING" "$@"; }

echo "[sync] $SRC -> $SIBLING:$DST（rsync 增量）"
_T0=$(date +%s)
sshpass -e rsync -az --delete \
  --exclude='__pycache__' --exclude='*.pyc' --exclude='data/' \
  --exclude='.grape/skills.bak' --exclude='static-dist.bak' \
  -e "ssh $SSH_OPTS" \
  "$SRC/src" "$SRC/scripts" "$SRC/configs" "$SRC/deploy" "$SRC/docs" \
  "root@$SIBLING:$DST/"
echo "[sync] 传输完成 $(( $(date +%s) - _T0 ))s"

_ssh "set -e
  cd $DST
  chown -R grape:grape src scripts configs deploy docs
  if [ -d $TENANT_DST/src ]; then
    rsync -a --delete src/ $TENANT_DST/src/
    chown -R orgtest:orgtest $TENANT_DST/src
  fi
  echo '[sync] 属主与租户镜像完成'"

if [ "${1:-}" = "--sync-only" ]; then
  echo "[sync] --sync-only：跳过部署"
  exit 0
fi

echo "[sync] 远端部署（deploy3db.sh）"
_ssh "cd $DST && bash deploy/deploy3db.sh"
echo "[sync] 总耗时 $(( $(date +%s) - _T0 ))s"