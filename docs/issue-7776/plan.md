# Issue #7776 — 方案设计

## 方案
在 `src/domains/runtime/routes/webhook.py` 的 `_a2a_guard_skip_response`
`cross_channel_active` 分支补齐结构化字段：

- 新增 `_a2a_trigger_channel(event_type)`：`a2a_event` → `a2a`，`issue_comment` /
  `issue_updated` 保留，其余事件类型与空值统一归一为 `unknown`；
- 从 holder 读取 `agent` / `status` / `event_type`，输出顶层与 `detail` 字段：
  `existing_seq`、`existing_status`、`agent_type`、`trigger_channel`、
  `suggested_action=wait_or_skip`；
- `message` 使用实际触发通道并说明下游由既有事件推进，可等待或跳过；
- 保留 409、`error_code=A2A_GATE_CROSS_CHANNEL_ACTIVE`；仅在可排队通道保留 queue
  语义，issue/coding 节点在途互斥命中时清除排队提示。

## 契约
`contracts/a2a_handoff_response.schema.json` 增量登记 `agent_type` /
`trigger_channel` / `suggested_action`。

## 测试
`tests/runtime/test_issue_7776_a2a_cross_channel_structured.py`。