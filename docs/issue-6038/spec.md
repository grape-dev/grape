# Spec: Issue #6038 — PR 触发 coding 工位按 PR head 同步

## 目标
PR 触发的 coding 优化任务初始化时，worktree 必须与 PR head 一致（HEAD == head.sha），
避免 Agent 在仅含基线的 `feat/issue-N-pr-P` 分支上静默开工并自行 checkout/reset。

## 范围
- 派发侧：direct / worker / requeue 三条建树入口在被审 PR 场景把
  `GRAPE_REVIEW_HEAD_SHA` / `GRAPE_REVIEW_HEAD_REF` 传给 `ensure_issue_worktree`。
- 物化侧：coding + 主仓 PR 维度（`pr_number` + `strict_delivery`）工位按 head.sha
  补取提交并 `reset --hard` 当前 PR 维度本地分支；HEAD 不一致/不可刷新 fail-closed。
- head 缺失时用 `pulls get` 补取 head.sha/head.ref；抖动/404 不得回落基线自洽。
- 无 PR 的单仓 Issue 工位与关联仓（`strict_delivery=False`）行为不变。

## 非目标
- QA inspector 既有 detached `delivery_sha` 对齐逻辑（#4842）改造。
- 直接推送/合并 PR；基线分叉自愈（#4410）策略调整。

## 验收标准
- [x] 已有 PR 提交的 coding 优化任务就绪后 worktree HEAD == PR head.sha。
- [x] 只有 `pr_number` 时由 `pulls get` 补取 head 并对齐。
- [x] 同一工位复用时新一轮 head.sha 仍同步。
- [x] head 不可 fetch / 无法解析时显式失败，不在无 PR 提交的分支上开工。
- [x] 只读 gitdir 走 #2245 既有降级语义（告警 + 替代读取），不误判普通失败。
- [x] 无 PR 工位、关联仓工位行为不变；`repogit` / `workspace_order` /
      `git_writable` / `#4842` 回归通过。
