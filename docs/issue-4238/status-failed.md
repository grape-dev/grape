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
| 允许迁出 | `processing`（重派成功）、`cancelled`（人工取消） |
| 禁止 | 直接 `completed`（confirm-done / admin-confirm-done 均返回 400） |

`failed` 是需求层状态，与组织聚合目标状态 `_ORG_AGG_TERMINAL_TARGETS` 中的
`failed` 语义无关，二者不可复用。

## 失败回写判定

失败终态收口（`_fail_event`、`update_event_status`、`update_event_complete`）统一调用
`issues_center.mark_issue_failed_if_no_active_nodes(repo_key, issue_id, event_seq)`：

1. 该需求 `agent_tasks` 中除本次失败事件外不存在 `ACTIVE_TASK_STATUSES`
   （`queued` / `dispatched` / `running` / `pending_self_report`）节点；
2. 该需求当前 `status` 为 `active` 或 `processing`。

两个条件同时满足才把 `issue.status` 置 `failed`，否则保持原状态。

## 多节点中途失败口径

- **无其它在跑节点** → `issue.status=failed`，需求详情显示「失败待处置」，看板进入失败列。
- **仍有节点在跑** → `issue.status` 保持 `processing`，失败仅体现在事件 / 节点层；
  待所有节点收敛且仍无成功收口时，最后一次失败回写再落 `failed`。
- **重派成功** → `issue.status` 由 `failed` 恢复为 `processing`，失败列 / 失败标记消失；
  恢复动作幂等，仅 `failed` 命中，不覆盖并发完成的 `completed` / `cancelled`。

## 看板与查询

- `pipeline_constants` 新增 `FAILED_ISSUE_STATUS`，并把 `failed` 纳入
  `RESUMABLE_ISSUE_STATUSES`（人工处置可恢复）。
- `routes/issues.py` 两处 `status` Query 校验放开 `failed`；需求列表默认截断把
  `failed` 视为非终态，保证失败需求不被终态截断隐藏。
- `IssuesView.vue` 新增独立失败列与游标（`BOARD_CURSOR_OF_COL.failed='failed'`、
  `BOARD_CURSOR_STATUSES.failed='failed'`）；PR 伪卡片事件 `failed` 不再映射为
  `cancelled`。
- `issues_center` 的状态 `IN (...)` 过滤、取消集合同步补充 `failed`。

## 兼容性

- `completed` / `cancelled` 语义不变。
- `failed` 可被人工取消，但不可直接确认完成。
- 存量数据的 `status` 不变，无需迁移。