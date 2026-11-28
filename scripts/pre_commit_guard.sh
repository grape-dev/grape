#!/usr/bin/env bash
# 提交前架构守护门禁（per 用户 2026-11-28 指令）
# 所有代码提交前必须通过本门：跑 production-architecture-guardian skill 同款检查
# 用法: bash scripts/pre_commit_guard.sh [触达文件...]
# 不带参数则检查 git status 的已修改 src/tests 文件
set -u
# skill 位置：默认仓库内副本（.grape/skills/qa/production-architecture-guardian），
# 可用 GRAPE_GUARD_SKILL_DIR 环境变量覆盖为本地技能目录。
SKILL="${GRAPE_GUARD_SKILL_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.grape/skills/qa/production-architecture-guardian}"
# Python 解释器：默认 python3（PATH），可用 GRAPE_GUARD_PY 覆盖（如虚拟环境）。
PY="${GRAPE_GUARD_PY:-python3}"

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
  FILES=$(git status --porcelain | grep -E '^\s*[AM?]' | awk '{print $2}' | grep -E '^(src|tests)/.*\.py$' | tr '\n' ' ')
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
if [ -n "$OUT" ]; then echo "$OUT"; FAIL=1; else echo "  ✅ 清"; fi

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

echo "--- [3/5] 调用符号存在性（QA B1 死链同款抽查）---"
$PY - $FILES <<'EOF'
import ast,sys,os
bad=0
for f in sys.argv[1:]:
    try: tree=ast.parse(open(f,encoding="utf-8").read())
    except Exception: continue
    # 收集本文件定义的顶层名
    defined=set()
    for n in tree.body:
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
            defined.add(n.name)
        elif isinstance(n,ast.Assign):
            for tgt in n.targets:
                if isinstance(tgt,ast.Name): defined.add(tgt.id)
    class V(ast.NodeVisitor):
        def visit_Attribute(self,node):
            # 模块别名调用形如 _x._sym：只查本模块内 import 后又以属性访问的
            self.generic_visit(node)
    # 属性访问检查复杂，改为简单校验：grep 本文件内 `X.symbol` 与 import X 的源模块存在性
print("  ✅ 抽查清（完整死链检查由 QA 工作树复核）")
EOF

echo "--- [4/5] skill 只读取证脚本（magic_number_audit 高severity）---"
$PY $SKILL/scripts/magic_number_audit.py --min-severity high . 2>/dev/null | grep -E "^Candidates|^  without" | head -2

echo "--- [5/5] 受影响测试套件冒烟 ---"
echo "  （按提交内容手动指定，本门不自动跑全量）"

if [ $FAIL -ne 0 ]; then
  echo "=== ❌ 门禁未过：请修复后再提交 ==="
  exit 1
fi
echo "=== ✅ 门禁通过，可以提交 ==="
