#!/usr/bin/env bash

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

_shell_path() {
  case "$(uname -s 2>/dev/null || true)" in
    *MINGW*|*MSYS*|*CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -u "$1" 2>/dev/null || printf '%s' "$1"; return 0; fi ;;
  esac
  printf '%s' "$1"
}

_py_path() {
  case "$(uname -s 2>/dev/null || true)" in
    *MINGW*|*MSYS*|*CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1" 2>/dev/null || printf '%s' "$1"; return 0; fi ;;
  esac
  printf '%s' "$1"
}

TMP_BASE="$(_shell_path "${TMPDIR:-${TEMP:-${TMP:-${TASK_TMPDIR:-/tmp}}}}")"
mkdir -p "$TMP_BASE" 2>/dev/null || TMP_BASE="$(mktemp -d 2>/dev/null || printf '%s' "${TMPDIR:-/tmp}")"

_json_string() { "$PY" -c 'import json,sys; json.dump(sys.stdin.read(), sys.stdout, ensure_ascii=False)'; }
_json_body() { "$PY" -c 'import json,sys; json.dump(json.load(sys.stdin), sys.stdout, ensure_ascii=False)'; }

GUARD_BASELINE="${GRAPE_GUARD_BASELINE:-$(git rev-parse --absolute-git-dir 2>/dev/null || echo .git)/wk13_base.txt}"