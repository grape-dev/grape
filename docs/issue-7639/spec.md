# Spec: Issue #7639 — 推送失败后未归档未推送提交

> Target Branch: weekly-mys | 2026-12-21

## Objective
coding 交付被判为「未推送 / 不可验证」时，在任务终态（含重置被推迟）之前归档
`worktree.bundle`；待复核可凭 bundle 自愈重推；无 PR 的待复核（含 repush 失败/403）
在 N 轮后落终态并给出可操作原因，终态在任务与事件侧可见；push/fetch 真实 stderr
落入 `task_messages.output`。

## Scope
- A：先归档、后清理/登记；`defer_workspace_reset_if_in_flight()` 在
  `record_deferred_reset()` 之前归档；归档按「任务 + 工作区」幂等去重。
- B：`recheck_pending_delivery()` / `recheck_pending_deliveries_once()` 无 PR 时
  若存在 bundle 尝试一次 repush；无 PR 的每轮复核（含 repush 失败/403）计轮次，
  N 轮后落终态并写可操作原因，同时追加 `delivery_recheck_terminal` 事件供任务/
  事件侧展示。repush 外部鉴权口径保持既有仓库成员校验，不放开机器身份越权（评审未过时
  的收敛形态）。
- C：push/fetch 工具结果 stderr 落入 `task_messages.output`。

> 口径说明（B 项）：Issue Spec 原文为「无 bundle 且无 PR」到达上限后落终态。本实现将
> 「无 PR（含 bundle 重推失败/403）」也纳入有界终态——仅对无 bundle 收口会让「有
> bundle 但重推始终失败」的记录永久 pending，与 Objective「待复核不会无限 pending」
> 冲突；因此以「无 PR」为终态判据，bundle 重推失败同样计轮次。

## Commands
- 测试：`python3 -m pytest -q`
- 编译：`python3 -m py_compile <changed files>`

## Acceptance
- 推送失败终态归档目录存在 `worktree.bundle`，`git bundle verify` 通过。
- 重置推迟时 deferred 记录与 bundle 并存。
- 跨机调用 `POST /api/issues/<id>/workspace/repush` 可创建远端分支，重复调用返回
  `already=true`。
- 无 PR 的待复核（无 bundle 或 bundle 重推失败/403）N 轮后落终态并给出可操作原因，
  事件侧可见终态码与下一步。
- push/fetch 失败 stderr 可在 `task_messages.output` 查到。
- 正常交付（有 PR）不产生多余归档；repush 幂等语义不变。