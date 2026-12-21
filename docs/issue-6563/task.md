# Task: Issue #6563 — a2a_event 身份契约

- [x] 新增 `src/domains/runtime/a2a_event_identity.py`（写入补字段 / 读取兜底）
- [x] `append_event` / `append_queued_a2a_event` 落库前补齐身份字段
- [x] `/api/a2a/status` events[] 增加 `summary`/`source_agent`/`target_agent`
- [x] events list/detail 透出 `source_agent`/`target_agent`
- [x] 跨流水线 a2a_event 标题兜底去掉「Cross-pipeline」链路文案
- [x] `title_backfill` 将遗留链路文案标题纳入占位判定
- [x] 新增回归测试 `tests/runtime/test_issue_6563_a2a_event_identity.py`
- [x] 运行新增测试与相关既有测试
- [x] 自审查（代码质量 + 开源前置增量检查）
- [x] 创建 PR 并通知 QA