#!/usr/bin/env bash
# 提交前架构守护门禁（per 用户 2026-11-28 指令）
# 所有代码提交前必须通过本门：跑 production-architecture-guardian skill 同款检查
# 用法: bash scripts/pre_commit_guard.sh [触达文件...]
# 不带参数则检查 git status 的已修改 src/tests 文件
set -u
# skill 位置：默认仓库内副本（.grape/skills/org/production-architecture-guardian）。
# 放 org/ 是因为 sync_skills.sh 会整目录清空 qa/ 等 agent 目录、只保留 org/；
# 放在 qa/ 下的仓库独有技能活不过一次同步（QA I-1）。
# 可用 GRAPE_GUARD_SKILL_DIR 环境变量覆盖为本地技能目录。
SKILL="${GRAPE_GUARD_SKILL_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.grape/skills/org/production-architecture-guardian}"
# Python 解释器（Issue #7595 统一发现链）：GRAPE_GUARD_PY/GRAPE_PYTHON →
# VIRTUAL_ENV → 项目 .venv → python3 → python → Windows py -3（不写死 home）。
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
  if [ -n "$_cand" ]; then printf '%s -3' "$_cand"; return 0; fi
  return 1
}
PY="$(_pick_py || true)"
[ -n "$PY" ] || { echo "[guard] 未找到可用 python 解释器（GRAPE_GUARD_PY/GRAPE_PYTHON/VIRTUAL_ENV/.venv/python3/python/py -3）" >&2; exit 1; }
_native_tmp() {
  _base="${TMPDIR:-${TEMP:-${TMP:-${TASK_TMPDIR:-}}}}"
  if [ -z "$_base" ]; then
    $PY -c 'import tempfile; print(tempfile.mkdtemp(prefix="grape-guard-"))'
    return 0
  fi
  case "$(uname -s 2>/dev/null || true)" in
    *MINGW*|*MSYS*|*CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -w "$_base"; return 0; fi ;;
  esac
  printf '%s' "$_base"
}
TMP_BASE="$(_native_tmp)"; mkdir -p "$TMP_BASE" 2>/dev/null || TMP_BASE="$($PY -c 'import tempfile;print(tempfile.mkdtemp(prefix="grape-guard-"))')"
# jq 替代配方（jq 仅可选快路径；无 jq 用 Python 标准输入 → json.dump 标准输出）：
#   printf '%s' "$payload" | _json_string
#   printf '%s' "$json" | _json_body
_json_string() { $PY -c 'import json,sys; json.dump(sys.stdin.read(), sys.stdout, ensure_ascii=False)'; }
_json_body() { $PY -c 'import json,sys; json.dump(json.load(sys.stdin), sys.stdout, ensure_ascii=False)'; }

cd "$(git rev-parse --show-toplevel 2>/dev/null || pwd)"

if [ $# -gt 0 ]; then
  FILES=""
  for _f in "$@"; do
    case "$_f" in
      *.py) FILES="$FILES $_f" ;;
    esac
  done
  FILES="${FILES# }"
else
  FILES=$(git status --porcelain | grep -E '^\s*[AM?]' | awk '{print $2}' | grep -E '^(src|tests)/.*\.py$' | while read -r _p; do [ -f "$_p" ] && echo "$_p"; done | tr '\n' ' ')
fi
[ -z "$FILES" ] && { echo "[guard] 无触达 py 文件，跳过"; exit 0; }

echo "=== 提交前架构守护门禁（skill: production-architecture-guardian v3）==="
FAIL=0

echo "--- [1/5] pyflakes 硬项（undefined name / redefinition）---"
if ! $PY -c "import pyflakes" >/dev/null 2>&1; then
  echo "  ⚠️ 指定解释器缺 pyflakes 模块（设置 GRAPE_GUARD_PY 指向带 pyflakes 的环境），本项跳过"
  OUT=""
else
  OUT=$($PY -m pyflakes $FILES 2>&1 | grep -vE "imported but unused|f-string is missing|assigned to but never used" || true)
fi
if [ -n "$OUT" ]; then
  # base 存量豁免（QA 口径：base 同在的 finding 不判 PR）——对 origin/weekly-13 同文件比对，
  # base 也报同项的视为存量放行，只有本 PR 新引入的才红。
  NEWONLY=""
  while IFS= read -r line; do
    [ -z "$line" ] && continue
    _f=$(echo "$line" | cut -d: -f1)
    _msg=$(echo "$line" | sed 's/^[^:]*:[0-9]*:[0-9]*: *//' | cut -c1-44)
    _tmp=$(mktemp "$TMP_BASE/guard_base_XXXXXX.py")
    git show "origin/weekly-13:$_f" 2>/dev/null > "$_tmp"
    _cnt=$($PY -m pyflakes "$_tmp" 2>&1 | grep -c "$_msg" || true)
    rm -f "$_tmp"
    [ "$_cnt" -eq 0 ] && NEWONLY="$NEWONLY
$line"
  done <<< "$OUT"
  if [ -n "$NEWONLY" ]; then echo "$NEWONLY"; echo "  ❌ 本 PR 新引入"; FAIL=1
  else echo "  ✅ 清（base 存量豁免：非本 PR 引入项放行）"; fi
else
  echo "  ✅ 清"
fi

echo "--- [2/5] AST 顶层重复定义（B1/F3 同款检查）---"
DUPS=$($PY - $FILES <<'EOF'
import ast,sys
from collections import Counter
for f in sys.argv[1:]:
    try: t=ast.parse(open(f,encoding="utf-8").read())
    except Exception as e: print(f"  ❌ {f}: parse error {e}"); continue
    d=[k for k,v in Counter(n.name for n in t.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))).items() if v>1]
    if d: print(f"  ❌ {f}: 重复顶层定义 {d}"); FAIL=1
EOF
)
if echo "$DUPS" | grep -q "❌"; then echo "$DUPS"; FAIL=1; else echo "  ✅ 清"; fi

echo "--- [3/5] 调用符号存在性（QA B1 死链同款：from X import sym 静态验证）---"
# r17 F3 落地：真实校验每个 from-import 的符号在目标模块中存在（AST 收集 import 名
# → importlib 解析目标模块 → hasattr 核验）。B1 事故（_gra._vcs_issue_lookup）与
# F2（_CONTENTS_TRUNCATION_SUSPECT_THRESHOLD）均属此类，本步可拦。
$PY - $FILES <<'EOF'
import ast, sys, importlib, importlib.util
bad = 0
for f in sys.argv[1:]:
    try:
        tree = ast.parse(open(f, encoding="utf-8").read())
    except Exception as e:
        print(f"  ❌ {f}: parse error {e}"); bad += 1; continue
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src."):
            try:
                mod = importlib.import_module(node.module)
            except Exception as e:
                print(f"  ❌ {f}: import {node.module} 失败: {e}"); bad += 1; continue
            seen_syms = set()
            for a in node.names:
                if a.name == "*" or a.name in seen_syms:
                    continue
                seen_syms.add(a.name)
                if hasattr(mod, a.name):
                    continue
                # 包内子模块（from pkg import mod）：hasattr 未挂载时查 find_spec
                # 目标模块非包（无 __path__）时 find_spec 抛 ModuleNotFoundError → 即无子模块
                try:
                    if importlib.util.find_spec(f"{node.module}.{a.name}") is not None:
                        continue
                except (ModuleNotFoundError, ValueError):
                    pass
                print(f"  ❌ {f}: from {node.module} import {a.name} —— 目标模块无此符号（死链）")
                bad += 1
sys.exit(1 if bad else 0)
EOF
if [ $? -ne 0 ]; then FAIL=1; else echo "  ✅ from-import 符号全部存在"; fi

echo "--- [4/5] skill 只读取证脚本（magic_number_audit 高severity）---"
$PY $SKILL/scripts/magic_number_audit.py --min-severity high . 2>/dev/null | grep -E "^Candidates|^  without" | head -2

echo "--- [5/5] 受影响测试套件冒烟 ---"
echo "  （按提交内容手动指定，本门不自动跑全量）"

if [ $FAIL -ne 0 ]; then
  echo "=== ❌ 门禁未过：请修复后再提交 ==="
  exit 1
fi
echo "=== ✅ 门禁通过，可以提交 ==="
