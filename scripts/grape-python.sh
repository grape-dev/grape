#!/bin/bash
# 门禁脚本共用的 Python 解释器选择（Issue #6495）：check-all.sh、Makefile lint 与直调门禁
# 脚本（check-openapi-endpoints.py）都从这里取解释器。
#
# 候选顺序：GRAPE_PYTHON → /opt/grape/.venv → 仓库 .venv → ~/grape/.venv → python3。
# 探测面 = 门禁脚本运行的运行期依赖闭包（fastapi/sqlalchemy/pymysql/bcrypt/yaml）；
# 在这些依赖齐备的候选里优先带 ruff 的解释器（F811 门禁需要 ruff，齐备者能跑完整个门禁）。
#
# GRAPE_PYTHON 是显式指定：它缺依赖或不存在时直接失败并给出装包指引，不回退到候选链。
# 候选链全不可用时同样打印装包指引并 exit 1，调用方据此中止而不是回退到缺依赖的 python3。
#
# 用法：
#   bash scripts/grape-python.sh                 # stdout = 选中的解释器；失败 exit 1
#   bash scripts/grape-python.sh --adequate PATH # PATH 是否满足运行期依赖，rc 0/1，无输出
_RUNTIME_PROBE='import fastapi, sqlalchemy, pymysql, bcrypt, yaml'
_RUNTIME_FACE="${_RUNTIME_PROBE#*import }"   # 指引用的依赖清单，与探针同源

_guide() {
  echo "[FATAL] $1" >&2
  echo "  修复一：给该解释器装门禁依赖：<venv-python> -m pip install -e '.[all]'（ruff 见 [dev]）" >&2
  echo "  修复二：设 GRAPE_PYTHON=/path/to/python 指向已装依赖的解释器" >&2
  exit 1
}

if [ "${1:-}" = "--adequate" ]; then
  [ -n "${2:-}" ] || { echo "用法: $0 --adequate <python>" >&2; exit 2; }
  exec "$2" -c "$_RUNTIME_PROBE" >/dev/null 2>&1
fi

_repo="$(cd "$(dirname "$0")/.." && pwd)"

if [ -n "${GRAPE_PYTHON:-}" ]; then
  "$GRAPE_PYTHON" -c "$_RUNTIME_PROBE" >/dev/null 2>&1 \
    || _guide "GRAPE_PYTHON=$GRAPE_PYTHON 不满足门禁运行期依赖（$_RUNTIME_FACE）"
  printf '%s\n' "$GRAPE_PYTHON"
  exit 0
fi

_usable=""
for _cand in "/opt/grape/.venv/bin/python" "$_repo/.venv/bin/python" "$HOME/grape/.venv/bin/python" "python3"; do
  "$_cand" -c "$_RUNTIME_PROBE" >/dev/null 2>&1 || continue
  [ -n "$_usable" ] || _usable="$_cand"
  if "$_cand" -m ruff --version >/dev/null 2>&1; then printf '%s\n' "$_cand"; exit 0; fi
done
if [ -n "$_usable" ]; then printf '%s\n' "$_usable"; exit 0; fi

_guide "找不到具备门禁运行期依赖（$_RUNTIME_FACE）的 Python；候选：/opt/grape/.venv/bin/python, $_repo/.venv/bin/python, $HOME/grape/.venv/bin/python, python3"