# Plan: Issue #7822

## 1. Chat 任务完成回执
- 新增纯函数 `normalize_chat_result`（`src/domains/runtime/engine/result_display.py`）：
  复用 `parse_agent_output_json` 解析结构化 result，返回 `(summary_text, structured_result)`。
- `chat_messages` 新增 `structured_result` 列（注册式迁移 + schema），消息 API 兼容返回；
  列清单由 `CHAT_MESSAGE_COLUMNS` 单源派生 INSERT 与行映射。
- `service.py` / `direct_executor.py` / `routes/chat.py` 写入任务会话时统一归一化：正文写摘要，
  结构化字段独立存储；Chat SSE done/text 携带结构化结果，前端统一按结果卡片渲染。
- 结果字段 schema 在 `result_display.RESULT_FIELDS` 与 ChatView `RESULT_SECTIONS` 对齐
  （含 verdict/test_evidence），摘要列表分隔符跟随前端 locale。
- `ChatView.vue` 渲染摘要正文并折叠展示全部结构化字段；next_step 内部动作码映射为本地化产品名，未知值不展示；
  历史消息从 content 解析原始 JSON，解析失败回退原文。

## 2. Chat 建单正文透传与回读
- `git_repo_api.IssueCreateBody` 增加 `description` 别名，与 `body` 统一落为 Issue 正文。
- 两个建单入口（`routes/issues.py -> create_task_via_issue`、`git_repo_api.create_issue`）共用
  `issue_create_fields.verify_issue_create_result`：回读字段与正文，正文为空或不一致时尝试补偿写入一次并重读；
  仍不一致返回 422 可归因错误并携带已创建的 Issue 编号。
- 回读通道不可用按 #7088 口径记录告警并保留建单成功（避免瞬时读失败误报未落库）。

## 3. 测试
- 后端：结构化 result 归一化与消息存储、建单正文别名/回读/补偿/错误路径。
- 前端：结构化回执渲染、历史 JSON 解析与解析失败回退。