# Spec: Issue #5286 — QA worktree 本地基线 ref 过期导致变更面误判

## 目标
修复 QA 会话 worktree 使用过期本地基线 ref 做 `git diff <base>...HEAD`，把已合入历史
产物误计入本次 PR 变更的问题，保证基线 diff 的变更文件数与平台 `pulls files` 的
`changed_files` 一致。

## 范围
- `src/domains/runtime/engine/repogit.py`：inspector（qa/sre）工作区基线与基线 ref 刷新。
- `.grape/skills/qa/code-quality/qa-cli/references/qa-runbook.md`：基线 diff 改用
  `origin/$WORK_BRANCH`，Step A1/A2 增加基线 ref 新鲜度自检与告警。

## 方案
1. `_validate_issue_baseline` 对 inspector 仍执行基线 ref 刷新：`git fetch origin <base>`
   并同步 `origin/<base>` 与本地 `<base>` ref；仅刷新 ref，**不移动 HEAD、不做 ff**，
   保持 HEAD=交付 sha 语义。
2. worktree 初始化/复用检出 PR head 后**显式** fetch 基线并更新本地基线 ref。
3. qa runbook 基线 diff 统一以远端权威 `origin/$WORK_BRANCH` 为基准；Step A1/A2 增加
   「本地基线 ref 是否落后 origin」自检与显式 `WARN baseline_ref_stale` 告警。

## 验收标准
- [ ] 复现场景（origin 已含 run 产物、本地基线落后）下，基线 diff 不再包含已合入产物。
- [ ] QA worktree 初始化/复用后 `origin/<base>` 为最新，本地基线不落后。
- [ ] qa runbook Step A1/A2 含基线 ref 新鲜度自检并能提示落后。
- [ ] 现有测试通过；新增回归测试覆盖 inspector 基线刷新。

## 非目标
- PR 本身的代码改动审查逻辑、评分口径。
- coding 工作区分支归属/脏树闸门（已由既有基线闸门覆盖）。