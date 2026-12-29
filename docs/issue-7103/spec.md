# Issue #7103 需求文档：A2A 排队/派发阶段 events.skill 落库一致性

## 背景

`events.skill` 只在执行期由 `update_event_config` 回填，事件在 `queued` / `dispatched`
阶段的该列为空，事件 list/detail 顶层 `skill` 显示为空，与
`payload._a2a_queue.dispatch.skill_name` 的派发快照不一致；退避重排队再落 `queued`
时必须保留已解析的 skill，不得清空。

## 目标

- 入队（`append_queued_a2a_event`）与派发（`append_event`）建立 A2A 事件时，把入队前
  已解析的 `skill_name` 写入 `events.skill`。
- `_a2a_queue.dispatch.skill_name` 与 `events.skill` 同源一致（绑定变更以派发期为准）。
- 引擎不可达重排队、退避续投、TTL 过期留痕均不清空 `events.skill`。

## 验收标准

- [ ] `queued` 事件 list/detail 顶层 `skill` 非空且等于 `_a2a_queue.dispatch.skill_name`
- [ ] `dispatched` 事件顶层 `skill` 与派发快照同源一致
- [ ] 退避重排队（engine_unreachable / retry / expired）后 `events.skill` 保持不变
- [ ] 既有调用方（未传 skill）行为不变；补 queued/dispatched 两阶段一致性回归

## 范围外

- 事件读侧 SQL 投影（`routes/events.py` 已读 `events.skill`，无需改动）
- 执行期技能选择/绑定逻辑
