#!/usr/bin/env bash
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="/usr/local"
ARCH="auto"

while [ $# -gt 0 ]; do
  case "$1" in
    --src)    SRC="$2"; shift 2 ;;
    --prefix) PREFIX="$2"; shift 2 ;;
    --arch)   ARCH="$2"; shift 2 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

if [ "$ARCH" = "auto" ]; then
  case "$(uname -m)" in
    x86_64|amd64)  PLAT="linux-x64" ;;
    aarch64|arm64) PLAT="linux-arm64" ;;
    *) echo "不支持的架构: $(uname -m)（可用 --arch linux-x64/linux-arm64 手动指定）"; exit 1 ;;
  esac
else
  PLAT="$ARCH"
fi

TGZ="$(ls "$SRC"/colbymchenry-codegraph-${PLAT}-*.tgz 2>/dev/null | head -1 || true)"
if [ -z "$TGZ" ] || [ ! -f "$TGZ" ]; then
  echo "未找到 ${PLAT} 平台包: ${SRC}/colbymchenry-codegraph-${PLAT}-*.tgz（跳过 codegraph 安装）"
  exit 0
fi

DEST="$PREFIX/lib/node_modules/@colbymchenry/codegraph-linux-${PLAT}"
BIN="$PREFIX/bin/codegraph"

CUR_VER=""
if [ -x "$BIN" ]; then
  CUR_VER="$("$BIN" --version 2>/dev/null || true)"
fi
PKG_VER="$(basename "$TGZ" | sed -E 's/^colbymchenry-codegraph-linux-[a-z0-9]+-([0-9.]+)\.tgz$/\1/')"
if [ -n "$CUR_VER" ] && [ "$CUR_VER" = "$PKG_VER" ]; then
  echo "codegraph ${CUR_VER} 已安装（$BIN），跳过"
  exit 0
fi

echo "安装 codegraph ${PKG_VER} (${PLAT}) → $PREFIX ..."
mkdir -p "$DEST" "$PREFIX/bin"
tar xzf "$TGZ" -C "$DEST" --strip-components=1
ln -sf "$DEST/bin/codegraph" "$BIN"

VER="$("$BIN" --version 2>/dev/null || echo "验证失败")"
echo "codegraph 安装完成: $VER"
[ "$VER" != "验证失败" ]
