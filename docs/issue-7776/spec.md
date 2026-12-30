# Issue #7776 — /api/a2a 同 issue+agent 在途事件结构化冲突响应

## 目标
`/api/a2a` handoff 判重分支命中同 issue+agent 阶段的在途事件时，返回可程序化识别
的结构化冲突响应，携带 `existing_seq` / `existing_status` / `agent_type` /
`trigger_channel` / `suggested_action`，调用方无需解析自由文本即可决定等待或跳过。

## 范围
- 保留既有 HTTP 409 冲突语义与 `cross_channel_active` 跳过码。
- 触发通道按既有事件类型归一（`issue_comment` / `issue_updated` / `a2a`，
  其余或未绑定事件统一为 `unknown`）。
- issue/coding 节点在途互斥不可排队：响应清除排队提示并与 `suggested_action=wait_or_skip` 对齐。
- 补充顺序单测：`issue_comment` 先触发 issue 站任务，随后 a2a handoff 到同
  issue+agent 阶段；并覆盖正常无在途事件路径回归。
- 同步对外响应契约 schema。

## 验收
- 结构化 409 含上述字段，`suggested_action=wait_or_skip`。
- 正常无在途事件交办路径行为不变。
- 相关测试通过。