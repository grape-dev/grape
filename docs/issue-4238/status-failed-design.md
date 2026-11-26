# 需求失败态（failed）状态口径（Issue #4238）

## 背景

事件 / 任务失败后，原有实现只把 `events` / `agent_tasks` 置为 `failed`，没有回写
`issue` 卡片行，需求因此长期停留在「处理中」，看板也没有失败列。

本设计新增需求层状态 `failed`，展示为「失败待处置」，仅用于**单节点失败且该需求
已无其它在跑节点**的场景。

## 状态定义

| 项 | 值 |
|----|----|
| `issue.status` | `failed` |
| 展示名 | 失败待处置 |
| 允许迁入来源 | `active` / `processing` |
| 允许迁出 | `processing`（重派成功 / POST `/issues/{id}/resume`）、`cancelled`（人工取消）、`pending_review`（迟到审核点结算） |
| 禁止 | 直接 `completed`（confirm-done / admin-confirm-done 均返回 400） |

`failed` 是需求层状态，与组织聚合目标状态 `_ORG_AGG_TERMINAL_TARGETS` 中的
`failed` 语义无关，二者不可复用。

## 失败回写判定

失败终态收口统一走**同一份判定口径**，分两个入口复用同一实现：

- 事件终态钩子已持独立事务（`_fail_event`、`update_event_status`、
  `update_event_complete`）→ `issues_center.mark_issue_failed_if_no_active_nodes`；
- 已在 `db_lock` / sweeper 专用连接事务内的级联与孤儿判死路径
  （`_cascade_event_terminal`、`_recover_orphan_event_terminal`，及其调用方
  `update_task_status`、`converge_event_to_task`、`engine/cleanup.py` 的
  stuck-event sweeper、`sweep_no_session.py`）→
  `issues_center.mark_issue_failed_with_cursor`（同口径、不加锁、不提交，避免在
  临界区内嵌套获取不可重入的 `db_lock`）。

判定条件：

1. 该需求 `agent_tasks` 中除本次失败事件外不存在 `ACTIVE_TASK_STATUSES`
   （`queued` / `dispatched` / `running` / `pending_self_report`）节点；
2. 该需求当前 `status` 为 `active` 或 `processing`。

两个条件同时满足才把 `issue.status` 置 `failed`，否则保持原状态。因此
「runtime 离线、sweeper 兜底回收」这条 Issue #4238 原始复现路径同样会落 `failed`。

## 多节点中途失败口径

- **无其它在跑节点** → `issue.status=failed`，需求详情显示「失败待处置」，看板进入失败列。
- **仍有节点在跑** → `issue.status` 保持 `processing`，失败仅体现在事件 / 节点层；
  待所有节点收敛且仍无成功收口时，最后一次失败回写再落 `failed`。
- **重派成功** → `issue.status` 由 `failed` 恢复为 `processing`，失败列 / 失败标记消失；
  恢复动作幂等，仅 `failed` 命中，不覆盖并发完成的 `completed` / `cancelled`。
- **人工恢复** → `POST /issues/{id}/resume` 同时接受 `cancelled` 与 `failed`，均回到
  `processing` 并从最后完成节点重派；前端失败卡「恢复」按钮复用该入口。

## 终态保护（迟到/自动路径不得复活 failed）

- `public/__init__.py` 的 `issue_status_sync`（`set_issue_stage` 同步 status）把
  `failed` 纳入保留集合，后续阶段推进不会把失败单据改回 `processing`。
- `ensure_issue_task` 复用分支对 `failed` 加守卫：迟到事件（issue_comment / a2a /
  回调）不得重新武装为 `active`，仅显式重派/`resume` 可变。
- `pipeline_constants.TERMINAL_TASK_STATUSES` 与 `patrol.issue_terminal` 纳入 `failed`，
  巡检/自动补偿不再把失败需求当作断链再派发。

## 允许 failed → completed 的显式例外

以下路径**不是**通用的「failed 直接完成」出口，仅在明确的人工/聚合收口语义下放行，
故保留：

- `close_issue_tasks`：仅当 `stage=done` 且推进方为人工（`owner_agent ∈ {user, admin}`）
  时把 `failed` 一并收敛为 `completed`；非人工推进的 `done` 只降级为 `pending_review`。
- `finalize_org_issue_aggregation`：组织聚合目标态已由聚合结果决定（含 `failed` /
  `needs_review` / `completed` / `cancelled`），此处按聚合目标覆盖子需求终态，属于
  聚合结算而非用户直接确认完成。

**明确排除**：`terminal_disposition.close_issue` 从 `_CLOSABLE_ISSUE_STATUSES` 中排除
`failed`（该集合虽与 `RESUMABLE_ISSUE_STATUSES` 同源，但单列失败移除），避免「终态载体
人工处置 → close」把失败单旁路成 `completed` 而绕过 confirm-done 的 400 门。失败单只能
经 `resume` 恢复或人工取消。

## 看板与查询

- `pipeline_constants` 新增 `FAILED_ISSUE_STATUS`，并把 `failed` 纳入
  `RESUMABLE_ISSUE_STATUSES`（人工处置可恢复）。
- `routes/issues.py` 两处单 `status` Query 校验与两处多状态 `statuses=` 服务端白名单
  均放开 `failed`（仓库列表 400 文案同步更新），保证看板失败列
  `statuses=failed` 与 mine 视图正确过滤。
- 需求列表默认截断把 `failed` 视为非终态，保证失败需求不被终态截断隐藏。
- `IssuesView.vue` 新增独立失败列与游标（`BOARD_CURSOR_OF_COL.failed='failed'`、
  `BOARD_CURSOR_STATUSES.failed='failed'`）；PR 伪卡片事件 `failed` 不再映射为
  `cancelled`。
- `issues_center` 的状态 `IN (...)` 过滤、取消集合、`_PENDING_REVIEW_SOURCE_STATUSES`
  与 `_TASK_STATUS_FLOWS` 同步补充 `failed`。

## 兼容性

- `completed` / `cancelled` 语义不变。
- `failed` 可被人工取消或恢复，但不可直接确认完成（聚合/人工关单例外见上）。
- 存量数据的 `status` 不变，无需迁移；回滚后残留的 `failed` 行按未知状态兼容，
  需人工取消或恢复处置。
