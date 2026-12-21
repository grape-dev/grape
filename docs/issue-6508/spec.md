# Spec: Issue #6508 — task_terminal 重置前置活跃 successor 会话守卫

> Target Branch: weekly-mys | 2026-12-13 | P1

## Objective
任务终态（task_terminal）触发的 worktree 重置，在删除工作树前先判定「同 Issue 同 PR
工位是否存在活跃 successor 会话」。存在则保留现场并登记推迟；不存在则维持原重置与
归档语义。

## 背景
`docs` 无设计变更。实证：`issues/6456/pr-3460/coding` 在新 coding 会话运行、正在
编辑文件/跑 pytest 时被前一任务的终态清理整体删除，未提交改动只能靠
`.grape/archive/6456/coding-reset.json` 的 bundle + dirty.patch 手工恢复。

## Scope
### In Scope
- 终态重置入口（`remove_issue_worktree_if_pushed`）前置活跃 successor 会话判定：
  同 Issue、同 PR 工位、排除当前任务自身的 `dispatched/running` 任务；执行态租约
  与派生子进程存活引用共用 `workspace_in_flight` 同一谓词。
- 命中的处置：保留工作树（不删、不归档为已重置），登记机器可读推迟记录。
- 带 `task_id` 的清理入口（交付恢复/终态）复用同一守卫，覆盖「检查→删除」竞态；
  巡检与人工 `force` 重置保持既有语义。
- 推迟记录：`{archive}/{issue}/<agent>[-pr-<p>]-reset-deferred.json`，含 issue、
  worktree、原因、活跃会话标识、计划触发口径；重置真正执行后清除。

### Out of Scope
- 不改动会话启动/退出协议与引擎适配层。
- 不改造 bundle/dirty.patch 归档格式。
- 不自建重置队列：重置由占用工位的 successor 会话终态清理（或巡检 TTL 兜底）执行。

## Acceptance Criteria
- [x] 同工位存在活跃 successor 会话时，终态重置不删除其 worktree，未提交改动保持可用。
- [x] 无活跃会话时重置行为与现状一致，`artifacts/workspace-<task>.patch` 与
      `.grape/archive` 归档保留。
- [x] 推迟有日志与记录可追溯（issue、worktree 路径、原因、活跃会话标识、计划触发/上界）。
- [x] 推迟的重置在活跃会话终态后由该会话的终态清理自动执行，不残留陈旧 worktree。
- [x] DB 探测失败 fail-closed（保留现场），现有测试通过，新增测试覆盖两条路径。