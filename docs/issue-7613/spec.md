# Spec: Issue #7613 — 跨流水线移交未终结旧场景同阶段运行中 issue 事件导致新流水线 A2A 只能排队

> 目标基线：`weekly-mys`（base `749ec0e49d`）

## Objective

跨流水线/跨场景移交（`cross_scene_handoff`）完成后，旧场景同 Issue、同阶段（`agent=issue`）的
非终态事件必须被原子收口为 `superseded`；`a2a handoff` 在明确移交的前提下支持接管语义，不再因
通道被旧域事件占用而只返回 409 `cross_channel_active` 排队。

## Scope

### In Scope
- `cross_scene_handoff` 落库事务内对旧场景同 Issue、同阶段非终态事件的收口与留痕。
- `a2a handoff` 命中 `cross_channel_active` 时的移交接管分支与结构化拒绝字段。
- 源节点发起与第三方（vod/issue 分析侧）发起两条移交入口统一收口。
- 跨场景移交接管集成用例。

### Out of Scope
- 设备状态与引擎运行时可用性判定。
- 事件表结构变更（库表迁移）。
- 观测大盘与告警口径调整。
- 非移交场景的并发/排队策略重设计（仍保持原有 409 判定）。

## Acceptance Criteria
- [ ] 跨场景移交完成后，旧场景同阶段非终态事件全部为终态 `superseded`，且带
  `superseded_by_seq` / `superseded_reason` / `target_scene_id`。
- [ ] 移交目标场景的 `a2a handoff` 不再返回 409 `cross_channel_active`，接管后该 Issue
  同阶段在途事件恒为 1。
- [ ] 非移交场景的通道占用仍返回 409，并带 `existing_seq` / `existing_state` /
  `queue_allowed` 结构化字段。
- [ ] 并发发起移交与派发时只有一路落库，其余结构化 `event_skipped`，在途事件数不出现 2。
- [ ] 集成用例覆盖源节点发起移交、第三方发起移交、非移交冲突三条路径。
