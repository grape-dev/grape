# Task — Issue #6660（B/C）

1. `src/kernel/chat_conv_index_metrics.py`：索引健康 + 撞键事件的可安装收集器。
2. `src/domains/insight/observability/__init__.py`：注册上述收集器。
3. `src/domains/runtime/migrations/chat_conv_index_health.py`：`classify_index_state`、
   `inspect_chat_conv_index`、`check_chat_conv_index_health`、`start_chat_conv_index_health`。
4. `src/api/server_tasks.py`：`start_event_tasks` 接线周期巡检。
5. `src/kernel/session_manager.py`：general 撞键 → 结构化事件 + 新 cid 重试 1 次 → 结构化可恢复错误。
6. `src/domains/runtime/routes/chat.py`：`new_conversation` 捕获并映射 503 结构化错误。
7. 测试：`tests/runtime/test_issue_6660_chat_conv_index_health.py`（判据四形态）、
   `tests/runtime/test_issue_5444_general_conversation_new_id.py`（补撞键恢复两端）。
8. 文档：`docs/issue-6660/{spec,plan,task}.md`（本目录）。