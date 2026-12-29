# step4_workflow_review.sh — qa-cli Step 4 工作流审查（Agent Work Loop 五维取证；来源：references/qa-runbook.md L279-L313，正文逐字节迁出）
# 用途：基线分支/代码根/五维取证/CI 四档降级取证；失败分支显式 unobserved（命令原文），不静默跳过
# 入参：$REPO_OWNER / $REPO_NAME / $PR_NUMBER / $WORK_BRANCH（或 $GRAPE_WORK_BRANCH）/ 可选 $SRC_ROOT；无位置参数
# 退出码：0=取证流程执行完成（含 absent/unobserved 显式输出）；非 0=脚本自身异常（不据此判 PR 不通过）
# 调用：bash skills/qa/code-quality/qa-cli/scripts/steps/step4_workflow_review.sh
STEPS_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$STEPS_DIR/lib_files_json.sh"
# ① 基线分支自足：Step A1 已解析 $WORK_BRANCH；本块可独立执行，故先兜底到注入的 $GRAPE_WORK_BRANCH
WORK_BRANCH="${WORK_BRANCH:-${GRAPE_WORK_BRANCH:-}}"; : "${WORK_BRANCH:?未设置 WORK_BRANCH/GRAPE_WORK_BRANCH（Step A1 未执行且平台未注入）}"

# ② 代码根（子目录布局仓）：$SRC_ROOT 显式优先 → 取 PR 改动文件目录逐级上溯探测包根标记 SKILL.md 再 AGENTS.md
#    → 兜底 "."（仓根）。本仓根与 skills/qa/code-quality/qa-cli 下均无 AGENTS.md（404），故 SKILL.md 为主标记；
#    tree 只出仓根单层、无 --path，仅作兜底。
F() { grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out; }
load_files_list() {
  local raw
  if ! raw="$(F 2>&1)"; then
    printf 'pulls files 失败：%s\n' "$raw" >&2
    return 1
  fi
  printf '%s' "$raw" | files_json | python3 -c 'import json,sys; [print(x.get("filename","")) for x in json.load(sys.stdin)]'
}
if [ -z "${SRC_ROOT:-}" ]; then
  while IFS= read -r f; do d="$(dirname "$f")"
    while [ "$d" != "." ] && [ "$d" != "/" ]; do
      for m in SKILL.md AGENTS.md; do
        grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$d/$m" --ref "$WORK_BRANCH" --json-out >/dev/null 2>&1 && { SRC_ROOT="$d"; break 2; }
      done
      d="$(dirname "$d")"
    done
    [ -n "${SRC_ROOT:-}" ] && break
  done < <(load_files_list)
fi
SRC_ROOT="${SRC_ROOT:-.}"; echo "SRC_ROOT=$SRC_ROOT（代码根；下列路径以此前缀拼接）"

# ③ 五维取证：每条 contents 均锚定 --ref "$WORK_BRANCH"；404/空 → 显式 absent，unobserved（命令原文），不静默跳过
probe() { local p="$1" why="$2" out; out="$(grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$p" --ref "$WORK_BRANCH" --raw 2>&1)" \
  || { printf 'absent，unobserved（命令原文：grape git-repo contents --owner %s --repo %s --path %s --ref %s --raw）→ %s\n' "$REPO_OWNER" "$REPO_NAME" "$p" "$WORK_BRANCH" "$why"; return 0; }
  printf '%s\n' "$out"; }
grape git-repo tree --owner "$REPO_OWNER" --repo "$REPO_NAME" --ref "$WORK_BRANCH" --depth single --json-out   # 目录树（兜底定位；$WORK_BRANCH 见 Step A1）
probe "${SRC_ROOT:+$SRC_ROOT/}AGENTS.md" 任务理解/受控执行
probe "${SRC_ROOT:+$SRC_ROOT/}spec" 任务理解
probe "${SRC_ROOT:+$SRC_ROOT/}tests" 变更验证
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path .github/workflows --ref "$WORK_BRANCH" --json-out   # CI 工作流定义（仓根固定路径；隐藏目录 404 见下 ②）
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out                     # 审查/合并记录
# CI 状态取证四档降级（checks list --ref → 平台门禁评论 → 工作流定义 → 本工位复算；前档命中即停，完整脚本与证据标注见 qa-troubleshooting.md「CI 取证四档降级」）
HEAD_SHA="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha",""))')"
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
