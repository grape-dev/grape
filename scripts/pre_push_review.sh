#!/usr/bin/env bash
set -u
_GUARD_SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
. "$_GUARD_SCRIPT_DIR/_guard_env.sh"
QUICK=0; [ "${1:-}" = "--quick" ] && QUICK=1

echo "════ 预推统一扫描（三线 skill 本地等价）════"
FAIL=0

echo "── [1/4] 提交门禁（production-architecture-guardian 同款）"
_push_files=$(git diff --name-only HEAD 2>/dev/null | grep '\.py$' | while read -r _p; do [ -f "$_p" ] && echo "$_p"; done | tr '\n' ' ')
bash scripts/pre_commit_guard.sh $_push_files || FAIL=1

echo "── [2/4] 合规快查（openspec §0 凭据 / §3-8 开发机路径）"
BAD=$(git diff HEAD 2>/dev/null | grep -E '^\+' | grep -E '(AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|glpat-|BEGIN [A-Z ]*PRIVATE KEY|/home/[a-z]+/|/Users/[a-z]+/)' | grep -vE '(\.md:|test|哨兵|placeholder|example)' | head -5)
if [ -n "$BAD" ]; then echo "$BAD"; echo "  ❌ 疑似凭据/开发机路径入 diff"; FAIL=1; else echo "  ✅ 清"; fi

echo "── [3/4] 影响面机械检索（触达符号 → 全调用点 → 源级断言套件）"
SYMS=$("$PY" - <<'PYEOF'
import ast, subprocess, sys
diff_files = subprocess.run(["git","diff","--name-only","HEAD"],capture_output=True,text=True).stdout.split()
for f in diff_files:
    if not f.endswith(".py") or not __import__("os").path.exists(f):
        continue
    try:
        old = subprocess.run(["git","show",f"HEAD:{f}"],capture_output=True,text=True).stdout
        new = open(f,encoding="utf-8").read()
        ot, nt = ast.parse(old), ast.parse(new)
    except Exception:
        continue
    old_map = {}
    for n in ast.walk(ot):
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
            old_map.setdefault(n.name, n)
    hunk = subprocess.run(["git","diff","HEAD","--",f],capture_output=True,text=True).stdout
    changed_lines = [l[1:] for l in hunk.split("\n") if l[:1] in "+-"]
    for d in ast.walk(nt):
        if isinstance(d,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)) and d.name in old_map:
            src_new = ast.get_source_segment(new, d) or ""
            src_old = ast.get_source_segment(old, old_map[d.name]) or ""
            if src_new != src_old or any(d.name in l for l in changed_lines):
                print(d.name)
PYEOF
)
if [ -z "$SYMS" ]; then
  echo "  （无改动函数——跳过）"
else
  CORE_SYMS=$(echo "$SYMS" | grep -vE '^__.*__$' || true)
  if [ -z "$CORE_SYMS" ]; then CORE_SYMS="$SYMS"; fi
  HIT_TESTS=$(for s in $CORE_SYMS; do grep -rln --include="*.py" "\b$s\b" tests/ src/ 2>/dev/null; done | grep -E '^tests/' | grep -v __pycache__ | sort -u | grep -E '\.py$' | head -80)
  if [ -z "$HIT_TESTS" ]; then
    echo "  （触达符号 ${SYMS:0:80}... 无源级断言套件命中）"
  else
    echo "  触达符号: $(echo $SYMS | tr '\n' ' ' | head -c 120)"
    echo "  命中测试套件（机械检索，不带主观筛选）:"
    echo "$HIT_TESTS" | sed 's/^/    /'
    if [ $QUICK -eq 0 ]; then
      echo "  → 运行命中套件..."
      RES=$("$PY" -m pytest -q --tb=no -p no:cacheprovider $HIT_TESTS 2>/dev/null | tail -1)
      echo "  $RES"
      if echo "$RES" | grep -qE "[1-9][0-9]* failed"; then
        _FAILED=$("$PY" -m pytest -q --tb=no -p no:cacheprovider $HIT_TESTS 2>/dev/null | grep FAILED | awk -F'::' '{print $1"::"$2}' | sort -u)
        git stash -q
        _BASE_FAILED=$("$PY" -m pytest -q --tb=no -p no:cacheprovider $HIT_TESTS 2>/dev/null | grep FAILED | awk -F'::' '{print $1"::"$2}' | sort -u)
        git stash pop -q
        _NEWONLY=$(comm -13 <(echo "$_BASE_FAILED") <(echo "$_FAILED"))
        if [ -n "$_NEWONLY" ]; then
          echo "  ❌ 影响面新增失败（基线对照后）："
          echo "$_NEWONLY" | sed 's/^/    /'
          FAIL=1
        else
          echo "  ✅ 影响面绿（存量红豁免：基线同样失败项不判 PR）"
        fi
      else
        echo "  ✅ 影响面绿"
      fi
    fi
  fi
fi

echo "── [4/4] 基线对比（双跑差值本地等价：失败集 vs weekly-13 基线）"
if [ $QUICK -eq 1 ]; then echo "  （quick 模式跳过）"; else
  "$PY" -m pytest -q --tb=no -p no:cacheprovider tests/mgmt/test_git_repo_api.py 2>/dev/null | grep FAILED | sort > "$TMP_BASE/.push_failset.$$.txt"
  _FAILSET="$TMP_BASE/.push_failset.$$.txt"
  if diff -q "$GUARD_BASELINE" "$_FAILSET" >/dev/null 2>&1; then
    echo "  ✅ git_repo_api 失败集与 weekly-13 基线零差异"
  else
    echo "  ⚠️ 失败集相对基线有漂移（人工判别新增项是否 PR 引入）："
    diff "$GUARD_BASELINE" "$_FAILSET" | head -8
  fi
  rm -f "$_FAILSET"
fi

echo "════ 扫描结束 ════"
[ $FAIL -ne 0 ] && { echo "❌ 未过——先修再 push"; exit 1; } || echo "✅ 全过——可以 push"
