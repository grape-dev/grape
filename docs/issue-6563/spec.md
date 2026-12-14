# Spec: Issue #6563 — a2a_event 补齐「移交来源 → 交办目标」元数据契约

## Objective

为 `a2a_event` 建立明确的「移交来源 → 交办目标」元数据契约：新增
`source_agent` / `target_agent` 独立字段，`title` 回归 Issue 标题，不再承载
跨流水线链路文案。防重复交办等消费方（vod-cli / issue-cli / QA）据目标字段
稳定判定，无需再从 title 推断。

## Scope

### In Scope

- 写入侧：`a2a_event` 落库时补写 `payload.source_agent`（移交/派发来源）与
  `payload.target_agent`（本次交办目标，等于 `agent_type`）。
- 来源推导：显式 `source_agent` > `payload.source_agent` >
  `source_seq`/`ref_seq` 指向源事件的 `agent_type` > 空串。
- 读取侧：`/api/a2a/status` 与 events list/detail 输出同一 seq 的
  `source_agent`/`target_agent`；`a2a status` events[] 补齐 `summary`。
- 历史兼容：缺字段的事件读取侧以 `agent_type` 作为目标兜底，来源不可判定时
  返回空串，不报错。
- `a2a_event` 标题收敛：只写 Issue 标题（不可用时用 `A2A: <target>` 占位），
  不再写入「Cross-pipeline handoff → …」；遗留链路文案标题按占位处理。

### Out of Scope

- 去重算法本身（时间窗、fingerprint、event_active_guard）不变。
- 历史事件数据回填迁移；不做前端改造。
- 下游技能侧判重流程改造。

## Acceptance Criteria

- [ ] 跨流水线移交（vod→issue）的 `a2a_event`，`a2a status` 与 events 两处
      `target_agent` 一致且等于实际交办目标（issue），`source_agent` 为 vod。
- [ ] 同一事件 `source_agent` 与 `target_agent` 独立可取，不依赖 title 推断。
- [ ] `a2a_event` 的 title 等于 Issue 标题，不含「→ …/vod」链路文案。
- [ ] `a2a status` events[] 补齐 `summary`，与 events 对同一 seq 口径一致。
- [ ] 历史无新字段事件读取不报错，目标回退为 `agent_type`。
- [ ] 现有测试通过，新增回归覆盖新字段与新口径。