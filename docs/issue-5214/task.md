# Issue #5214 — 任务拆解

| 里程碑 | 内容 | 状态 |
|--------|------|------|
| M1 | `ChatMessage.file_data` + 三/五链路透传与 prompt 注入 | done |
| M2 | 文件落盘 + `GET /chat/file/{conv_id}/{filename}` + xlsx 解析（含错误分支） | done |
| M3 | ChatView 文件入口/预览/发送 + 多语言词条 + 限额 | done |
| M4 | docs/help 附件支持矩阵 | done |
| M5 | feedback resolved 与 Issue 终态联动 | done |
| M6 | 契约重生成 + 新增测试 + 现有用例回归 | done |

## 测试
- `tests/runtime/test_issue_5214_chat_files.py`：解析/落盘/marker/读取端点/prompt 注入/xlsx 解析/错误分支。
- `tests/mgmt/test_issue_5214_feedback_resolved_guard.py`：非终态拒绝、终态放行。
- 回归：`tests/runtime/test_chat_multi_image_297.py`、arch/contracts 既有用例。