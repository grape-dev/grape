#!/usr/bin/env bash
# 守卫脚本共用环境（Issue #7595）：解释器发现链 / 原生临时目录 / jq-free JSON 配方。
# 由 pre_commit_guard.sh 与 pre_push_review.sh 在 cd 到仓库根后 source；调用方须已
# set -u。文件保存在 scripts/ 下，不单独执行。

# 解释器发现链：GRAPE_GUARD_PY/GRAPE_PYTHON → VIRTUAL_ENV → 项目 .venv →
# PATH python3 → python → Windows py -3（解析为真实解释器路径）。
# 返回单个可执行路径，调用方以引号包裹（路径可能含空格）。全部运行时解析，不写死机器路径。
_pick_py() {
  for _cand in "${GRAPE_GUARD_PY:-}" "${GRAPE_PYTHON:-}"; do
    [ -n "$_cand" ] && [ -x "$_cand" ] && { printf '%s' "$_cand"; return 0; }
  done
  if [ -n "${VIRTUAL_ENV:-}" ]; then
    for _cand in "$VIRTUAL_ENV/bin/python3" "$VIRTUAL_ENV/Scripts/python.exe" \
                 "$VIRTUAL_ENV/bin/python" "$VIRTUAL_ENV/Scripts/python"; do
      [ -x "$_cand" ] && { printf '%s' "$_cand"; return 0; }
    done
  fi
  _root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
  for _cand in "$_root/.venv/bin/python3" "$_root/.venv/Scripts/python.exe" \
               "$_root/.venv/bin/python" "$_root/.venv/Scripts/python"; do
    [ -x "$_cand" ] && { printf '%s' "$_cand"; return 0; }
  done
  for _name in python3 python; do
    _cand="$(command -v "$_name" 2>/dev/null || true)"
    [ -n "$_cand" ] && { printf '%s' "$_cand"; return 0; }
  done
  _cand="$(command -v py 2>/dev/null || true)"
  if [ -n "$_cand" ]; then
    # Windows py launcher 带 -3 参数，不能当可执行文件名回传给调用方；
    # 解析成真实解释器路径再返回。命令替换只去尾部换行、不去 CR，
    # 故显式剥掉 Windows 输出残留的 CR，否则 -x 判定为假并回落 return 1。
    _py_exe="$("$_cand" -3 -c 'import sys; print(sys.executable)' 2>/dev/null || true)"
    _py_exe="${_py_exe%$'\r'}"
    if [ -n "$_py_exe" ] && [ -x "$_py_exe" ]; then printf '%s' "$_py_exe"; return 0; fi
  fi
  return 1
}

PY="$(_pick_py || true)"
[ -n "$PY" ] || {
  echo "未找到可用 python 解释器（GRAPE_GUARD_PY/GRAPE_PYTHON/VIRTUAL_ENV/.venv/python3/python/py -3）" >&2
  exit 1
}

# 临时目录：bash 与（可能原生的）解释器口径不同，故分两条。临时目录本身只交给
# shell（mktemp/重定向/rm/diff），一律 POSIX——MSYS/Cygwin 下 TMPDIR/TEMP 常是原生
# `C:\...` 形式，经 cygpath -u 转回；仅当把路径作为参数交给解释器时才用 _py_path。
_shell_path() {
  case "$(uname -s 2>/dev/null || true)" in
    *MINGW*|*MSYS*|*CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -u "$1" 2>/dev/null || printf '%s' "$1"; return 0; fi ;;
  esac
  printf '%s' "$1"
}

# 交给解释器的路径转原生形式（POSIX 临时文件在 MSYS 下原生 python 读不到）。
_py_path() {
  case "$(uname -s 2>/dev/null || true)" in
    *MINGW*|*MSYS*|*CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1" 2>/dev/null || printf '%s' "$1"; return 0; fi ;;
  esac
  printf '%s' "$1"
}

TMP_BASE="$(_shell_path "${TMPDIR:-${TEMP:-${TMP:-${TASK_TMPDIR:-/tmp}}}}")"
mkdir -p "$TMP_BASE" 2>/dev/null || TMP_BASE="$(mktemp -d 2>/dev/null || printf '%s' "${TMPDIR:-/tmp}")"

# jq 替代配方（jq 仅可选快路径；无 jq 时用 Python 标准输入 → json.dump 标准输出）：
#   printf '%s' "$payload" | _json_string   # 输出 JSON 字符串体
#   printf '%s' "$json"    | _json_body     # 压缩/校验 JSON 体
_json_string() { "$PY" -c 'import json,sys; json.dump(sys.stdin.read(), sys.stdout, ensure_ascii=False)'; }
_json_body() { "$PY" -c 'import json,sys; json.dump(json.load(sys.stdin), sys.stdout, ensure_ascii=False)'; }

# 基线失败集文件：随仓库副本保存（.git/ 内），不依赖任何主目录路径。
GUARD_BASELINE="${GRAPE_GUARD_BASELINE:-$(git rev-parse --absolute-git-dir 2>/dev/null || echo .git)/wk13_base.txt}"