# Spec: Issue #6534 — 任务派发注入的 GRAPE_ISSUE_ID 必须是内部卡片主键

> 目标分支：weekly-mys | 类型 bug

## Objective

任务 env 注入 `GRAPE_ISSUE_ID` 时使用 `issue` 表内部主键，而不是仓库 Issue 编号；
消费侧因此能直接按主键调用 `pending-review`/`awaiting-input` 等接口，无需再猜。

## Scope

### In Scope

- 派发/重派/对话入队/direct 共用的 env 组装统一解析内部主键并附带来源标记。
- 事件引用可能是 `#N` 编号、内部主键或 `pr_*` 伪 id：带 `#` 按编号解析，裸引用先按
  主键回读、回读不到再按编号解析，绝不按编号列猜出另一个主键。
- 主键 ↔ 编号映射不一致时只告警并落 `GRAPE_ISSUE_ID_MISMATCH`，不静默覆盖。
- 解析失败不写空串、不把编号当兜底值，落 `GRAPE_ISSUE_ID_RESOLVE_FAILED`。

### Out of Scope

- 不改 `ISSUE_NUMBER`（仓库 Issue 编号）语义与注入口径。
- 不改变 PR 伪卡片（PR 域任务）的变量适用性判定。

## Acceptance Criteria

- [x] issue_number 与内部主键不同时注入内部主键而非编号。
- [x] 事件 issue_id 本身是内部主键时按主键沿用，不补建错误编号卡行。
- [x] 映射不一致时告警 + 溯源，不静默覆盖。
- [x] 解析失败不写空串、不把编号当兜底。
- [x] `build_task_env`（重派/对话入队）与派发主路径取同一内部主键。