# Events 事件接口（/api/events）

> 对外公开，认证：`get_current_user_or_api_key`。worker agent 结果获取核心。
> scope（x-token-scope）：`GET /api/events/detail/{seq}` = **dual**；操作类
> （terminate/redispatch/thread/chat/knowledge/stream） = **user_only**（`grape_` API Key / JWT；`tk_` → 403）。

## GET /api/events/{owner}/{repo} — 仓库事件列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{owner}` `{repo}` |
| Query | `page`、`limit`、`event_type`、`issue_id`、`status`、`engine_type`、`runtime_id`（均可选；组合为 AND） |
| 出参 | `{items: Event[], total}` |

Event 字段：`seq / repo_key / issue_id / event_type / source / agent_type / title / status / created_at / started_at / completed_at / duration / summary / result / actor / runtime / skill`

Event 行引擎字段（Issue #6537）：`runtime_id / engine_type / task_id`。
- `runtime_id`：该事件最新一次带 `runtime_id>0` 且与事件同仓库/同角色（Issue #6573）的任务（`agent_tasks.runtime_id`）对应的真实引擎实例 id。
- `engine_type`：上述实例 `agent_runtimes.name` 归一到 descriptor canonical（如 `atomcode` / `codearts` / `codearts-acp`）；云引擎四段 `engine:template:provider:provider_id` 取**首段**归一（如 `hermes:hermes-git-acp:s2:4` → `hermes`）。
- 历史事件（补齐前产生）或未派发事件：`runtime_id` 为 `null`、`engine_type` 为空串，不报错。

**`engine_type` / `runtime_id` 过滤（Issue #6537）**：`engine_type` 接受 descriptor canonical 或展示别名（如 `aishell` → `hwcloud`），按该引擎 canonical+aliases 匹配 `agent_runtimes.name`：一段名等值命中，云四段名按首段（`name:%`）命中，`codearts` 不会吞 `codearts-acp`；未注册值按**字面量**匹配（`%`/`_` 不作通配符，SQL 侧 `ESCAPE '|'`）；`runtime_id` 按真实实例 id 精确匹配；二者与既有过滤条件 AND 组合，无引擎记录的事件被排除。

---

## GET /api/events/detail/{seq} — 事件详情
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token 均可）

| Path | `{seq}` int |
| 出参 | Event 完整对象（含 payload、agent_logs、result） |
| 返回 | 200；404 |

---

## GET /api/events/{seq}/thread — 事件对话线程
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{seq}` int |
| 出参 | `[{role, content, created_at}]` |
| 返回 | 200 |

---

## DELETE /api/events/{seq}/knowledge/{scope} — 删除 Issue 知识

> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）。

| Path | `{seq}` / `{scope}` |
| 出参 | `{"ok": true}` |
| 返回 | 200；403 非 bot；400 |

---

## POST /api/events/{seq}/flow/reset — 流程重置

> scope：worker/内部端点（不走 /api/issues 契约标注）。请求头：`Content-Type: application/json`

请求体（FlowResetBody）：`{"to_stage": "vod"}`

| 出参 | `{"ok": true, "to_stage": "vod"}` |
| 返回 | 200；400 非关联 Issue 事件 |

---

## POST /api/events/{seq}/terminate — 终止事件（重派）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{seq}` int |
| 出参 | `{"ok": true}` |
| 返回 | 200 |

---

## POST /api/events/{seq}/redispatch — 重派事件

> 适用终态：failed / cancelled（Issue #566：用户取消与失败同权支持重新派发）；卡死 running>10min 同样适用。
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{seq}` int |
| 出参 | `{"status": "redispatched", "event_seq": n, ...}` |
| 返回 | 200；409 重派失败 |

---

## POST /api/events/{seq}/chat — 事件对话发送
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（ConversationMessage）：`{"message": "..."}`

| 出参 | agent 回复 |
| 返回 | 200 |

---

## POST /api/events/{seq}/chat/stream — 事件对话 SSE
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| 出参 | SSE 流 |
| 返回 | 200 |

---

## DELETE /api/events/{seq}/chat — 删除事件对话（清理线程）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

> Issue #100：清除该事件关联的对话消息（event_thread 记录删空）。

| Path | `{seq}` int |
| 出参 | `{"ok": true, "message": "对话已清理"}` |
| 返回 | 200 |

---

## POST /api/events/{seq}/chat/submit — 事件对话异步提交
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（ConversationMessage）：`{"message": "..."}`

> 提交对话查询到后台异步队列，返回 task_id；随后轮询 `GET /api/events/chat/task/{task_id}/status`。

| 出参 | `{"task_id", "seq", "status": "running"}` |
| 返回 | 200 |

---

## GET /api/events/chat/task/{task_id}/status — 事件对话异步状态
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{task_id}` |
| 出参 | `{"task_id", "status": "processing/completed/failed/not_found", "result": "..."}` |
| 返回 | 200 |

## GET /api/events/chat/task/{task_id}/stream — 事件对话异步流
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{task_id}` |
| 出参 | SSE 流（回放历史 + 实时追帧） |
| 返回 | 200 |