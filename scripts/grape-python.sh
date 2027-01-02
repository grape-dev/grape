#!/bin/bash
_RUNTIME_PROBE='import fastapi, sqlalchemy, pymysql, bcrypt, yaml'
_RUNTIME_FACE="${_RUNTIME_PROBE#*import }"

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
    || _guide "GRAPE_PYTHON=$GRAPE_PYTHON 不满足门禁运行期依赖（${_RUNTIME_FACE}）"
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

_guide "找不到具备门禁运行期依赖（${_RUNTIME_FACE}）的 Python；候选：/opt/grape/.venv/bin/python, $_repo/.venv/bin/python, $HOME/grape/.venv/bin/python, python3"