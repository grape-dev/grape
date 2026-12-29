# step4a_rerun_tests.sh — qa-cli Step 4a 变更验证（按 PR head 复跑仓库自带测试；来源：references/qa-runbook.md L326-L373，正文逐字节迁出）
# 用途：按 $HEAD_SHA 逐文件 contents --raw 落地任务私有目录并复跑仓库自带测试入口；只读取证，禁 git checkout
# 入参：$REPO_OWNER / $REPO_NAME / $PR_NUMBER / $HEAD_SHA / $RUN（临时目录片段提供）；无位置参数
# 退出码：0=复跑或六档 unobserved 降级完成；非 0=脚本自身异常（不据此判测试失败/不判 PR 不通过）
# 调用：bash skills/qa/code-quality/qa-cli/scripts/steps/step4a_rerun_tests.sh
# 前置：Step 4 已解析 $HEAD_SHA / $REPO_OWNER / $REPO_NAME / $PR_NUMBER（缺 $HEAD_SHA 时现取；取不到不外推）
STEPS_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$STEPS_DIR/lib_files_json.sh"
[ -n "${RUN:-}" ] && [ -d "$RUN" ] || { echo "前置检查未通过：RUN 未设置或目录不存在（先执行 references/temp-dir-snippet.md §1 片段取 \$RUN）" >&2; exit 1; }
HEAD_SHA="${HEAD_SHA:-$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha",""))')}"
if [ -z "$HEAD_SHA" ]; then
  echo "变更验证 unobserved（原因：head-unavailable）"
else
  # 任务级临时目录：$RUN 由 references/temp-dir-snippet.md 片段创建，本次落地目录再派生一层
  REPRO_DIR="$(mktemp -d "$RUN/repro.XXXXXX")"
  if [ -z "$REPRO_DIR" ]; then
    echo "变更验证 unobserved（原因：temp-unwritable）"
  else
    # 逐文件按 PR head 落地：contents 一律 --ref "$HEAD_SHA" --raw（禁止 WORK_BRANCH HEAD 冒充、禁止 git checkout）
    FAILS=""; FILES_UNPARSABLE=""
    RAW_FILES=""
    if ! RAW_FILES="$(grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out 2>&1)"; then
      printf 'pulls files 失败：%s\n' "$RAW_FILES" >&2
      FILES_UNPARSABLE=1
    elif ! FILES="$(printf '%s' "$RAW_FILES" | files_json | python3 -c 'import json,sys; [print(x.get("filename","")) for x in json.load(sys.stdin)]')"; then
      FILES_UNPARSABLE=1
    fi
    [ -n "${FILES:-}" ] || FILES_UNPARSABLE=1
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      d="$(dirname "$f")"
      mkdir -p "$REPRO_DIR/$d" 2>/dev/null || { FAILS="$FAILS materialize:$f"; continue; }
      grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$f" --ref "$HEAD_SHA" --raw \
        > "$REPRO_DIR/$f" 2>/dev/null || FAILS="$FAILS materialize:$f"
    done <<EOF
$FILES
EOF
    if [ -n "$FILES_UNPARSABLE" ]; then
      echo "变更验证 unobserved（原因：pulls-files-unparsable）"
    elif [ -n "$FAILS" ]; then
      echo "变更验证 unobserved（原因：materialize:${FAILS# })"
    elif ! command -v bash >/dev/null 2>&1; then
      echo "变更验证 unobserved（原因：dep-missing:bash）"
    else
      # 受检仓库自带测试入口：scripts/run-checks.sh 优先，缺失回退 scripts/check-all.sh（择一）
      RUNNER=""
      [ -f "$REPRO_DIR/scripts/run-checks.sh" ] && RUNNER="scripts/run-checks.sh"
      [ -z "$RUNNER" ] && [ -f "$REPRO_DIR/scripts/check-all.sh" ] && RUNNER="scripts/check-all.sh"
      if [ -z "$RUNNER" ]; then
        echo "变更验证 unobserved（原因：no-test-command）"
      else
        ( cd "$REPRO_DIR" && bash "$RUNNER" ) > "$RUN/repro-test.log" 2>&1
        echo "变更验证 observed（证据=local-recompute:$RUNNER,rc=$?）"
      fi
    fi
    # 作用域内清理：只回收本次 $REPRO_DIR（不越出 $RUN/$TMP，不清理共享根）
    rm -rf "$REPRO_DIR"
  fi
fi
