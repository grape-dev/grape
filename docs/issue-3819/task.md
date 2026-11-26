# Task: Issue #3819 实现拆解

| # | 任务 | 文件 | 验证 |
|---|------|------|------|
| 1 | 公共 helper：缓存 + 取名优先级 + `_tool_name_from_title` 迁入 | `src/domains/runtime/agents/acp_tool_names.py`（新增） | 单测直测 resolve/cache |
| 2 | hermes 适配器：tool_call remember + tool_call_update 取名/带 id + tool_finish dict 化 | `src/domains/runtime/agents/hermes_acp.py` | handle_line 用例（命中/未命中 × completed/failed） |
| 3 | hwcloud 适配器：同 2 + tool_use 补 tool_call_id | `src/domains/runtime/agents/hwcloud_acp.py` | 同上 |
| 4 | aishell 适配器：同 2 + tool_call 补 toolCallId 采集 | `src/domains/runtime/agents/aishell_acp.py` | 同上 |
| 5 | 沙箱 wrapper：实例级缓存 + emit 带 tool/tool_call_id | `src/domains/runtime/agents/sandbox/wrappers/acp_wrapper.py` | monkeypatch emit 用例 |
| 6 | executor NDJSON 消费对齐（tool_use/tool_finish dict 契约） | `src/domains/runtime/agents/executor.py` | 契约断言（wrapper 用例覆盖字段存在） |
| 7 | `_to_payload` 透传 tool_call_id | `src/domains/runtime/engine/task_log_stream.py` | _to_payload 单测 |
| 8 | direct_executor tool_finish 归档/日志保持可 grep 文案（取 `text`） | `src/domains/runtime/engine/direct_executor.py` | `_archive_log_message` 单测 |
| 8b | `task_messages` 增 `tool_call_id` 列（migration + schema_ddl） | `src/domains/runtime/migrations/task_messages_tool_call_id.py`（新增）+ `schema_ddl.py` + `db_setup.py` | 迁移守卫（版本唯一/后验） |
| 8c | 持久化回源透传 `tool_call_id`（落库 + list 读侧） | `src/domains/runtime/engine/service.py` | `list_task_messages(_recent)` 单测 |
| 9 | 单测文件 | `tests/runtime/test_issue_3819_tool_finish_attribution.py`（新增） | pytest |
| 10 | 回归门禁 | AGENTS.md 指定集 + `make lint` + `scripts/check-arch.py` | 全绿 |
