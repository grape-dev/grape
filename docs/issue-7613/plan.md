# Plan: Issue #7613 — 移交接管与旧场景同阶段事件收口

## 1. 统一收口函数（`event_store`）

- `close_inflight_events_for_handoff_on_cursor` 参数化阶段（默认 `issue`）与
  `superseded_by_seq`，跳过目标场景，收口其余场景同阶段非终态事件（running/dispatched/
  queued/failed/cancelled/skipped），保留 `handed_off*` 兼容字段并写入
  `superseded_by_seq` / `superseded_reason` / `target_scene_id` / `superseded_at`。
- `stamp_superseded_by_seq_on_cursor` 把第 6 步已收口的行在目标事件落库后指向最终新事件 seq。
- `find_cross_scene_handoff_for_scene` 按本单 `cross_scene_handoff.payload.target_scene_id`
  查找移交记录，供派发接管判定。

## 2. 两条移交入口统一

- `_cross_pipeline_handoff` 第 6 步 `cross_scene_handoff` 事件 `on_insert` 在同一事务内
  收口旧场景同阶段事件；第 7 步目标 `a2a_event` 落库时再次收口兜底并把
  `superseded_by_seq` 指向目标事件 seq。
- 移除按源场景收窄：第三方发起移交时 Issue 绑定场景可能已变换，按源场景判断会漏收口；
  统一改为「目标场景之外的同阶段非终态事件」全部收口。
- 派发失败/异常/目标事件未落库时沿用快照回滚还原旧事件。

## 3. a2a 派发接管分支（`a2a_dispatch_guard`）

- 目标 `agent=issue` 命中 Issue 级在途互斥，或 `claim_stage_guard` 被旧域持有者占用时，
  仅当存在目标场景等于当前派发场景的 `cross_scene_handoff` 记录且持有事件在旧场景，
  允许接管：同事务收口旧事件 + 抢占阶段守卫 + 新事件落库，旧事件与新守卫同事务提交。
- 非移交冲突保持 `cross_channel_active` 409，响应补充 `existing_state` / `queue_allowed`。
- 并发接管由 `db_lock` + 阶段守卫唯一约束保证只有一路落库，其余记结构化 `event_skipped`。

## 4. 测试

`tests/runtime/test_issue_7613_cross_scene_handoff_takeover.py`：源节点发起移交收口、
第三方发起移交收口、派发接管、无上下文旧事件的活跃去重绕过、非移交冲突 409 字段、
错目标场景不接管、并发接管单落库与 `event_skipped` 留痕。
