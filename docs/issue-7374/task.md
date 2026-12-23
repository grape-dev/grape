# Issue #7374 任务拆解

- [x] `chat_conversations` 加 `deleted_at`/`deleted_by`（DDL + 迁移 202612230001 + post_check）
- [x] runtime public：列清单扩展、列表/业务键查询过滤已删、`conversation_soft_delete`、`conversation_deleted_by_repo_issue`
- [x] session_manager：会话 dict 带软删字段、`soft_delete_conversation`、`has_deleted_task_conversation`
- [x] `chat.py`：删除路由改软删（越权/已删 404）；`ensure-issue` 不静默重建，返回 `deleted` 标记
- [x] 前端：`app.css` 删除按钮常显；`ChatView.vue` 处理后端 `deleted` 标记并提示
- [x] 测试：软删留痕/列表隐藏/消息保留、ensure-issue 不复活