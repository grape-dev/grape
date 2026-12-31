# Issue #7776 — 任务拆解

- [x] 定位 `/api/a2a` 判重分支（`_a2a_guard_skip_response` / `cross_channel_active`）。
- [x] 补齐 `existing_seq` / `existing_status` / `agent_type` / `trigger_channel` /
      `suggested_action` 结构化字段与触发通道归一。
- [x] 更新 `message` 与响应契约 schema。
- [x] 新增 `issue_comment` → a2a handoff 顺序用例及正常路径回归用例。
- [x] 运行相关测试与本地门禁电池。