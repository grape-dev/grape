# Issue #5214 — 实现方案

## 设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 传输形态 | base64 随消息（`file_data: [{name, data}]`） | 复用 image/video 既有链路，改动最小 |
| 解析位置 | 服务端（openpyxl 只读值） | agent 侧统一、可测试 |
| 存储位置 | `data/chat_files/<conv_id>/` | 与 `chat_images` 同款，便于回读 |
| 错误语义 | prompt 内嵌 `{"error":{"code","message"}}` | 单文件失败不拖垮整条消息 |

## 服务端
- `ChatMessage` 新增 `file_data`；`_parse_chat_file_items` / `_save_chat_files` / `_build_file_markers` / `_understand_files`；`serve_chat_file` 读取端点。
- 白名单扩展名 + conv_id/文件名字符白名单 + 路径归一化；单文件 5MB、最多 5 个。
- 五条链路（`/send`、`/send/stream`、`/submit`、`/send/async`、`_enqueue_chat`）落 marker + prompt 注入。

## 前端
- `pendingFiles` 状态、文件按钮（accept `.xlsx,.xlsm,.csv,.txt,.md,.json`）、预览/移除、`file_data` 载荷、限额词条；切会话/发送时清理。

## feedback
- `update_feedback_status` 在 `resolved`/`closed` 前查关联 Issue `status`，非终态返回 `ISSUE_NOT_TERMINAL`，不落库。

## 契约/文档
- 重生成 OpenAPI 并校验端点；`help/api/04-chat.md` 增补字段、端点、支持矩阵。