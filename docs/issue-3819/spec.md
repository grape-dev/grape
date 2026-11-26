# Spec: Issue #3819 — tool_finish 事件工具名恒为空（tool_call_update 未按 toolCallId 关联）

> 来源：Issue Agent 已发布 Spec（Issue #3819 评论「📋 Spec Document」），本文为 coding 侧落盘基线，口径与其一致。

## Objective
ACP 适配器在 `tool_call_update` 缺少 title/name 时仍能产出可归因的工具名，并让 `tool_finish` 事件携带 `toolCallId`，使日志、任务消息流、SSE 前端可按 id join 到同一次 `tool_use`。

成功标准：日志中 `"Tool  failed"` 匹配数为 0；每条失败的 `tool_finish` 均带非空工具名（命中缓存或 `unknown`）与 `tool_call_id`。

## Scope
### In Scope
- 三处 ACP 适配器 `hermes_acp.py` / `aishell_acp.py` / `hwcloud_acp.py` 的 `tool_call` / `tool_call_update` 分支口径统一（与 #976 兜底一致）。
- 任务/执行实例作用域的 `toolCallId → tool_name` 缓存（随执行实例销毁即清理，避免跨任务串名）。
- `task_log_stream._to_payload` 对 `tool_use` / `tool_finish` 的 `tool`、`tool_call_id` 字段透传。
- 沙箱路径同步对齐：`sandbox/wrappers/acp_wrapper.py` + `executor.py` NDJSON 消费分支。
- 单测覆盖 completed / failed × 缓存命中 / 未命中。

### Out of Scope
- `agents/failure_attribution.py` 不动。
- 「工具失败率」指标出口（另开可观测 Issue）。
- `tool_result` 事件字段契约（Open Question，另行决策）。

## Acceptance Criteria
- [ ] 仅带 `toolCallId` + `status=failed` 的 `tool_call_update`，同任务先前发过 `tool_call`：输出 `Tool <缓存工具名> failed`，事件含 `tool_call_id`。
- [ ] 无前置 `tool_call` 时输出 `Tool unknown failed`，`"Tool  failed"` 匹配数为 0。
- [ ] hermes / aishell / hwcloud 三适配器均有用例覆盖。
- [ ] 任务消息流/SSE 的 `tool_use` 与 `tool_finish` payload 均带 `tool_call_id`——实时 fanout 与 `task_messages` 持久化回源（SSE 存量补发 / 跨 master 尾随 / `GET /messages`）同字段。
- [ ] 单测覆盖 completed 与 failed、缓存命中与未命中。
- [ ] 现有测试全部通过。
