#!/usr/bin/env bash
# 预推统一扫描（per 用户 2026-11-28 指令：三线 skill 全拉本地，push 前统一扫描全过）
# 治「改一个问题又引出其他问题」：核心是 ③影响面机械检索——r14 事故（改归组键
# 只跑 4162 没跑 4341，12 红漏网）的根治。
# 用法: bash scripts/pre_push_review.sh          # 全流程
#       bash scripts/pre_push_review.sh --quick   # 只跑门禁+影响面（跳过长测试）
set -u
cd "$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
# 解释器发现链（Issue #7595）：GRAPE_GUARD_PY/GRAPE_PYTHON → VIRTUAL_ENV →
# 项目 .venv → PATH python3 → python → Windows py -3；不再写死主目录 testenv 路径。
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
[ -n "$PY" ] || { echo "未找到可用 python 解释器（GRAPE_GUARD_PY/GRAPE_PYTHON/VIRTUAL_ENV/.venv/python3/python/py -3）" >&2; exit 1; }
# 原生临时目录：MSYS/Cygwin 下经 cygpath -w 转原生路径，或回落 Python tempfile.mkdtemp()。
_native_tmp() {
  _base="${TMPDIR:-${TEMP:-${TMP:-${TASK_TMPDIR:-}}}}"
  if [ -z "$_base" ]; then
    $PY -c 'import tempfile; print(tempfile.mkdtemp(prefix="grape-push-"))'
    return 0
  fi
  case "$(uname -s 2>/dev/null || true)" in
    *MINGW*|*MSYS*|*CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -w "$_base"; return 0; fi ;;
  esac
  printf '%s' "$_base"
}
TMP_BASE="$(_native_tmp)"; mkdir -p "$TMP_BASE" 2>/dev/null || TMP_BASE="$($PY -c 'import tempfile;print(tempfile.mkdtemp(prefix="grape-push-"))')"
# jq 替代配方（jq 仅可选快路径；无 jq 时用 Python 标准输入 → json.dump 标准输出）：
#   printf '%s' "$payload" | _json_string   # 输出 JSON 字符串体
#   printf '%s' "$json" | _json_body        # 压缩/校验 JSON 体
_json_string() { $PY -c 'import json,sys; json.dump(sys.stdin.read(), sys.stdout, ensure_ascii=False)'; }
_json_body() { $PY -c 'import json,sys; json.dump(json.load(sys.stdin), sys.stdout, ensure_ascii=False)'; }
QUICK=0; [ "${1:-}" = "--quick" ] && QUICK=1

echo "════ 预推统一扫描（三线 skill 本地等价）════"
FAIL=0

# ── ① 门禁（架构守护同款硬检查）─────────────────────────────
echo "── [1/4] 提交门禁（production-architecture-guardian 同款）"
# 已删除文件过滤出 FILES（parse error 噪音消除）
_push_files=$(git diff --name-only HEAD 2>/dev/null | grep '\.py$' | while read -r _p; do [ -f "$_p" ] && echo "$_p"; done | tr '\n' ' ')
bash scripts/pre_commit_guard.sh $_push_files || FAIL=1

# ── ② 合规快查（openspec-pr-reviewer §0/§1 核心项本地等价）──
echo "── [2/4] 合规快查（openspec §0 凭据 / §3-8 开发机路径）"
BAD=$(git diff HEAD 2>/dev/null | grep -E '^\+' | grep -E '(AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|glpat-|BEGIN [A-Z ]*PRIVATE KEY|/home/[a-z]+/|/Users/[a-z]+/)' | grep -vE '(\.md:|test|哨兵|placeholder|example)' | head -5)
if [ -n "$BAD" ]; then echo "$BAD"; echo "  ❌ 疑似凭据/开发机路径入 diff"; FAIL=1; else echo "  ✅ 清"; fi

# ── ③ 影响面机械检索（★治「改一个引出另一个」的核心★）───────
echo "── [3/4] 影响面机械检索（触达符号 → 全调用点 → 源级断言套件）"
# 取本轮 diff 中被修改的函数/符号名（AST 级，比 grep 行级准）
SYMS=$($PY - <<'PYEOF'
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
    # 变更涉及的函数：定义源码被改，或名字出现在 diff 增删行里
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
  # 排除 dunder 噪音（__init__/__getattr__ 等会命中大量无关套件）；
  # 命中集合按「符号直接出现」并集，量级上限 80（不主观筛选，宁可多跑）。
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
      RES=$($PY -m pytest -q --tb=no -p no:cacheprovider $HIT_TESTS 2>/dev/null | tail -1)
      echo "  $RES"
      if echo "$RES" | grep -qE "[1-9][0-9]* failed"; then
        # 失败用例基线对照（存量豁免）：无改动基线同样红的用例（机械检索的撞名代价）不判 PR。
        _FAILED=$($PY -m pytest -q --tb=no -p no:cacheprovider $HIT_TESTS 2>/dev/null | grep FAILED | awk -F'::' '{print $1"::"$2}' | sort -u)
        git stash -q
        _BASE_FAILED=$($PY -m pytest -q --tb=no -p no:cacheprovider $HIT_TESTS 2>/dev/null | grep FAILED | awk -F'::' '{print $1"::"$2}' | sort -u)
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

# ── ④ base 基线对比（原子回归双跑差值的本地等价）─────────────
echo "── [4/4] 基线对比（双跑差值本地等价：失败集 vs weekly-13 基线）"
if [ $QUICK -eq 1 ]; then echo "  （quick 模式跳过）"; else
  $PY -m pytest -q --tb=no -p no:cacheprovider tests/mgmt/test_git_repo_api.py 2>/dev/null | grep FAILED | sort > "$TMP_BASE/.push_failset.$$.txt"
  _FAILSET="$TMP_BASE/.push_failset.$$.txt"
  if diff -q "${GRAPE_GUARD_BASELINE:-$HOME/tmp/wk13_base.txt}" "$_FAILSET" >/dev/null 2>&1; then
    echo "  ✅ git_repo_api 失败集与 weekly-13 基线零差异"
  else
    echo "  ⚠️ 失败集相对基线有漂移（人工判别新增项是否 PR 引入）："
    diff "${GRAPE_GUARD_BASELINE:-$HOME/tmp/wk13_base.txt}" "$_FAILSET" | head -8
  fi
  rm -f "$_FAILSET"
fi

echo "════ 扫描结束 ════"
[ $FAIL -ne 0 ] && { echo "❌ 未过——先修再 push"; exit 1; } || echo "✅ 全过——可以 push"
