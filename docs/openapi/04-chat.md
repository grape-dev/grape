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

| 出参 | 完整 assistant 回复（text/结构化） |
| 返回 | 200 |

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