#!/bin/bash
# 门禁脚本共用的 Python 解释器选择（Issue #6495）。唯一实现：check-all.sh、Makefile
# lint 与直调门禁脚本（check-openapi-endpoints.py）都从这里取解释器。
#
# 候选顺序：GRAPE_PYTHON 透传 → /opt/grape/.venv → 仓库 .venv → ~/grape/.venv → python3。
# 探测面 = 门禁脚本运行的运行期依赖闭包（fastapi/sqlalchemy/pymysql/bcrypt/yaml）；
# 在这些依赖齐备的候选里优先带 ruff 的解释器（F811 门禁需要 ruff，齐备者能跑完整个门禁）。
# 无可用候选时打印装包指引并 exit 1，调用方据此中止而不是回退到缺依赖的 python3。
#
# 用法：
#   bash scripts/grape-python.sh                 # stdout = 选中的解释器
#   bash scripts/grape-python.sh --adequate PATH # PATH 是否满足运行期依赖，rc 0/1，无输出
_RUNTIME_PROBE='import fastapi, sqlalchemy, pymysql, bcrypt, yaml'

if [ "${1:-}" = "--adequate" ]; then
  [ -n "${2:-}" ] || { echo "用法: $0 --adequate <python>" >&2; exit 2; }
  exec "$2" -c "$_RUNTIME_PROBE"
fi

if [ -n "${GRAPE_PYTHON:-}" ]; then
  printf '%s\n' "$GRAPE_PYTHON"
  exit 0
fi

_repo="$(cd "$(dirname "$0")/.." && pwd)"
_usable=""
for _cand in "/opt/grape/.venv/bin/python" "$_repo/.venv/bin/python" "$HOME/grape/.venv/bin/python" "python3"; do
  "$_cand" -c "$_RUNTIME_PROBE" >/dev/null 2>&1 || continue
  [ -n "$_usable" ] || _usable="$_cand"
  if "$_cand" -m ruff --version >/dev/null 2>&1; then printf '%s\n' "$_cand"; exit 0; fi
done
if [ -n "$_usable" ]; then printf '%s\n' "$_usable"; exit 0; fi

echo "[FATAL] 找不到具备门禁运行期依赖（fastapi/sqlalchemy/pymysql/bcrypt/yaml）的 Python；候选：" \
     "/opt/grape/.venv/bin/python, $_repo/.venv/bin/python, $HOME/grape/.venv/bin/python, python3" >&2
echo "  修复一：给某个候选解释器装依赖：<venv-python> -m pip install -e '.[all]'（ruff 见 [dev]）" >&2
echo "  修复二：设 GRAPE_PYTHON=/path/to/python 显式指定已装依赖的解释器" >&2
exit 1