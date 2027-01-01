# Chat 对话接口（/api/chat）

> 对外公开，认证：`get_current_user_or_api_key`。
> scope（x-token-scope）：全部 = **user_only**（`grape_` API Key / JWT；`tk_` → 403）。

## GET /api/chat/conversations — 会话列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `repo_key`（可选） |
| 出参 | `[{id, user_id, repo_key, title, conv_type, issue_number, created_at, last_active_at}]` |
| 返回 | 200 |

---

## POST /api/chat/conversations — 新建会话
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（NewConversationBody）：`{"repo_key": "owner/repo"}`

| 出参 | `{id, repo_key, title, ...}` |
| 返回 | 200 |

---

## DELETE /api/chat/conversations/{conv_id} — 删除会话
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{conv_id}` |
| 返回 | 200/204；404 |

---

## POST /api/chat/conversations/ensure-issue — 确保 Issue 会话
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（EnsureIssueConvBody）：`{"repo_key": "owner/repo", "issue_number": 5}`

| 出参 | `{id, ...}` |
| 返回 | 200 |

---

## GET /api/chat/messages/{conv_id} — 会话消息
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{conv_id}` |
| Query | `limit`（可选）、`before_ts`（可选） |
| 出参 | `[{role, content, created_at, structured_result?, ...}]` |
| 返回 | 200 |

---

## POST /api/chat/messages/{msg_id}/recall — 撤回消息
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{msg_id}`（消息 id，`chat_submit` 响应 `message_id` 或 `GET /messages` 列表 `id`） |
| 出参 | `{recalled: true, message_id, task_id, terminated}`（软删除 + 终止该轮 agent 执行） |
| 返回 | 200；400（非 user 消息）；404（消息不存在 / 非本人会话） |

说明（Issue #442）：仅限本人发送的消息；软删除保留原文供「重新编辑」；同轮 agent 回复一并软删除；direct 模式经 ChatTaskManager 终止，远端模式复用任务取消（#136）。

---

## POST /api/chat/send — 发送消息（普通）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（ChatMessage）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `message` | string | 消息内容（必填） |
| `repo_key` | string | 仓库 |
| `conversation_id` | string | 会话 ID |
| `image_data` | string | 图片 base64（可选） |
| `video_data` | string | 视频 base64（可选） |
| `file_data` | string | 文件附件 JSON 数组（可选）：`[{"name": "a.xlsx", "data": "data:...;base64,..."}]`，单个 ≤5MB、最多 5 个，支持 `.xlsx/.xlsm/.csv/.txt/.md/.json` |

| 出参 | 完整 assistant 回复（text/结构化） |
| 返回 | 200 |

### Chat 附件支持矩阵（Issue #5214）

| 类型 | 前端入口 | 允许扩展名 | 单条上限 | 数量上限 | 服务端处理 |
|------|---------|-----------|---------|---------|-----------|
| 图片 | 图片按钮（`image/*`） | png/jpg/jpeg | 5MB | 9 | 压缩落盘 + 图片理解注入 prompt |
| 视频 | 视频按钮（`video/*`） | 浏览器支持的视频 | 50MB | 1 | 视频理解注入 prompt |
| 文件 | 文件按钮 | `.xlsx`/`.xlsm`/`.csv`/`.txt`/`.md`/`.json` | 5MB | 5 | 存储抽象（OBS 优先，对象 key `chat_files/<conv_id>/<fname>`，本地回退），xlsx 解析为文本注入 prompt；解析失败返回结构化错误 |

文件随消息以 base64 提交，服务端保存后消息内容写入 `[chat_file:<url>:<name>]` 标记，可通过下方读取端点回读。

---

## GET /api/chat/file/{conv_id}/{filename} — 读取会话文件附件
> 需凭据（`grape_` API Key / JWT / `tk_` 会话 token）；附会话归属校验：非属主读他人会话附件 → 403，会话不存在 → 404（信息隐藏）

| Path | `{conv_id}`、`{filename}` |
| 出参 | 文件二进制（按扩展名返回对应 Content-Type） |
| 返回 | 200；400（路径非法）；401（未带凭据/凭据无效）；403（会话存在但不属于当前用户）；404（文件或会话不存在） |

---

## POST /api/chat/send/stream — 发送消息（SSE 流式）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

同上请求体。返回 SSE 流：`data: {delta: "..."}` … `data: {done: true, ...}`。

---

## POST /api/chat/send/async — 异步发送
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

同上请求体。出参：`{"task_id": "...", "status": "accepted"}`，随后轮询 `GET /api/chat/task/{task_id}/status`。

---

## GET /api/chat/task/{task_id}/status — 异步任务状态
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{task_id}` |
| 出参 | `{"status": "processing/completed/failed", "result": "..."}` |
| 返回 | 200 |

---

## GET /api/chat/task/{task_id}/stream — 异步任务流式结果
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{task_id}` |
| 出参 | SSE 流 |
| 返回 | 200 |

---

## POST /api/chat/tasks/{task_id}/cancel — 停止生成
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{task_id}`（该轮 `chat_submit` 返回的 `task_id`） |
| 出参 | `{cancelled: true, task_id, terminated}`；已终态任务幂等返回 `{cancelled: false, ...}` 或 `{cancelled: true, terminated: false}` |
| 返回 | 200；404（任务不存在 / 非本人会话） |

说明（Issue #7346）：仅限本人会话；停止当前一轮回复生成但不删除消息，保留已输出部分并标注「已停止」；direct 模式经 ChatTaskManager 终止，远端模式复用任务取消（#136）。

---

## POST /api/chat/feedback — 提交反馈
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（FeedbackBody）：`{"seq": int, "feedback_type": "create_issue", "comment": "..."}`

| 出参 | `{"ok": true}` |
| 返回 | 200 |

---

## GET /api/chat/config — 获取 Chat 配置
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `repo`（可选） |
| 出参 | `{backend, backend_name, settings, personal_engines, ...}` |
| 返回 | 200 |

---

## PUT /api/chat/config — 更新 Chat 配置
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

| 出参 | `{"ok": true}` |
| 返回 | 200 |

---

## POST /api/chat/submit — 提交（任务场景）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

| 出参 | 处理结果 |
| 返回 | 200 |

---

## GET /api/chat/analyze-image — 分析远程图片
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token）

| Query | `url`（必填，远程图片 URL） |
| 出参 | `{url, description}` |
| 返回 | 200 `{url, description}`；400（无效 url/重复参数）；403（域名不在允许列表）；413（图片过大）；422（缺失 url/无效图片数据）；429（限频）；502（下载失败） |

---

## GET /api/chat/image/{conv_id}/{filename} — 读取会话图片
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token）

| Path | `{conv_id}`、`{filename}` |
| Query | `thumb`（可选，`1` 返回缩略图） |
| 出参 | 图片二进制（`image/png` 或 `image/jpeg`） |
| 返回 | 200；400（无效路径）；404（图片不存在/会话不存在） |