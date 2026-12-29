# Spec: Issue #7520 — 跨流水线移交接续时同 issue+agent 非终态事件排队等待

## Objective
为 `a2a handoff` 增加跨流水线移交接续排队语义：当同 issue+agent 的前序事件仍在另一条流水线未终态时，不再返回裸 409，而是入队等待前序终态后自动派发；回执结构化返回 `existing_seq`、`existing_state`、`existing_scene_id`、`queued`。同流水线内真实重复交办保持既有拦截（409）语义。

## Scope
- 判重冲突区分「同流水线自身重复」与「跨流水线移交接续」。
- 跨流水线冲突默认排队（`queued` 行），由前序终态 drain 钩子自动补派。
- 排队/拒绝回执补 `existing_seq` / `existing_state` / `existing_scene_id` / `queued`，同步契约与文档。
- 不改变同流水线重复交办的拦截语义，不重构调度引擎。

## Acceptance Criteria
- [ ] 跨流水线移交接续命中前序非终态同 issue+agent 事件时返回 `queued=true` + 结构化字段，前序终态后自动派发一次。
- [ ] 同流水线真实重复交办仍被拦截，不产生重复派发。
- [ ] 排队/拒绝回执含 `existing_seq`、`existing_state`、`existing_scene_id`、`queued`，并写入契约与文档。
- [ ] 现有测试通过；新增测试覆盖跨流水线排队、终态自动派发、同流水线重复拦截。
