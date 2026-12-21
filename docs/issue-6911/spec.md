# Spec: Issue #6911 — PR 元数据写的 Issue 上下文判定

> Target Branch: weekly-mys | base 605100679e | 2026-12-15

## Objective
PR 元数据写的 fail-closed 守卫聚合多源派发事实判定 Issue 上下文：会话注入的
`ISSUE_NUMBER`/`PR_NUMBER`、任务↔Issue/PR 绑定、同会话成功的 PR 写事件，任一命中即视为
有上下文；全部未命中仍拒绝。拒绝响应列出已识别/未识别来源字段。

## Scope
### In Scope
- `agent_tasks` 单行读取：`issue_id` 的数字 Issue 号与 PR 订阅伪键 `#pr_<n>_<scene>`，
  以及 `env_extra` 注入的 `ISSUE_NUMBER`/`PR_NUMBER`。
- `outbound_content_ledger` 中同会话对该 PR 的建/改/评论写事件作为归属旁证；事件按 PR
  号段记账（`pr` 记 content_id=PR 号，`pr_write` 记 issue_number=PR 号）。
- `pr_ownership_no_task_context` 403 增加 `context.recognized` / `context.unrecognized`。
- PR 评论写侧补记 `pr_write` 归属旁证；写语义（标记、回读、一致性断言）不变。

### Out of Scope
- 不放宽 session token 的权限面与字段白名单（#6151/#6522 类另论）。
- 不改一致性断言口径与 PR 查询链路。

## Acceptance Criteria
- [x] 注入 `ISSUE_NUMBER` 命中 PR 显式关联，或会话仓注入 `PR_NUMBER` 等于目标时，
      `pulls update` 放行。
- [x] 任务绑定 Issue 命中 PR 显式关联时放行，既有行为不变。
- [x] 同会话已在同一仓写过该 PR（建/改/评论）时放行；跨仓同号 PR 与 Issue 号段评论
      不作为归属证据。评论仅在 PR 已按同一归属判定确属本会话时才记 `pr_write`，
      「评论成功」本身不授予归属。
- [x] chat 会话按无上下文处理，与 `resolve_session_task_issue` 同口径排除。
- [x] 确无上下文的关联仓 PR 仍 fail-closed，拒绝响应含已识别/未识别字段清单。
- [x] 有 Issue 锚点但上游详情不可用按 `pr_ownership_unverifiable` 拒绝。
