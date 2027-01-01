# Events 事件接口（/api/events）

> This doc contains no real IP, domain, password, account or token.

> 对外公开，认证：`get_current_user_or_api_key`。worker agent 结果获取核心。
> scope（x-token-scope）：`GET /api/events/detail/{seq}` = **dual**；`POST /api/events/{seq}/redispatch` = **dual**（`tk_` 仅可重派自身会话相关事件）；其余操作类
> （terminate/thread/chat/knowledge/stream） = **user_only**（`grape_` API Key / JWT；`tk_` → 403）。
> **CLI 说明**：grape CLI 命令与 API 的 **`operation_id` 精确关联**——`operation_id` 按
> `{根组}_{动词}` 拆分：`_` 前为 CLI 根命令组（`events`/`issues`/`tasks`/`scenes`...），`_` 后为组内子命令。
> 例：`events_list`→`grape events list`、`events_detail`→`grape events detail`、`events_chat_task_status`→`grape events chat task status`。
> 查命令：`grape <组> -h` / `grape <组> <动词> -h`；认证用 `GRAPE_API_TOKEN`/Web JWT（`tk_` 会话 → 403 的记 user_only）。
> ℹ️ **按 Issue 获取事件**（`GET /api/issues/{owner}/{repo}/{number}/events`，operation_id=`issues_events`）属
> Issues 接口，文档见 `11-issues.md`——CLI：`grape issues events --owner --repo --number`。

## GET /api/events/{owner}/{repo} — 仓库事件列表（operation_id=events_list）
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token 均可）；`tk_` 限定其绑定仓库（跨仓库 → 403）。

| Path | `{owner}` `{repo}` |
| Query | `page`、`page_size`、`status`、`issue`、`issue_number`（`issue` 的兼容别名）、`seq`、`engine_type`、`runtime_id`（均可选；组合为 AND） |
| 出参 | `{events: Event[], total, page, page_size, seq_scope: "live"}`（COUNT 与列表同源） |
| CLI | `grape events list --owner {owner} --repo {repo} [--page N --page_size N --status ...] [--issue N \| --issue_number N] [--seq S] [--engine_type T \| --runtime_id ID] --json-out` |

Event 字段：`seq / repo_key / issue_id / event_type / source / agent_type / title / status / created_at / started_at / completed_at / duration / summary / result / actor / runtime / skill`

Event 行引擎字段（Issue #6537）：`runtime_id / engine_type / task_id`。
- `runtime_id`：该事件最新一次带 `runtime_id>0` 的任务（`agent_tasks.runtime_id`）对应的真实引擎实例 id，可直接在 runtimes 视图按 id 精确匹配。
- `engine_type`：上述实例 `agent_runtimes.name` 归一到 descriptor canonical（如 `atomcode` / `codearts` / `codearts-acp`）。本地 worker 上报一段 canonical/alias 名；云引擎为四段 `engine:template:provider:provider_id`，取**首段**归一到 canonical（如 `hermes:hermes-git-acp:s2:4` → `hermes`）。
- 历史事件（补齐前产生）或未派发事件：`runtime_id` 为 `null`、`engine_type` 为空串，不报错。

**引擎归因口径（Issue #6537）**：在补齐 `runtime_id` / `engine_type` 之前，事件引擎归属只能靠 `engine_instance` 与 runtimes 视图 `instance_name` 做**字符串精确匹配**；**前缀推断无效**——同族的 `codearts` 与 `codearts-acp` instance 前缀相同，靠前缀无法区分。补齐后请以 `runtime_id` / `engine_type` 结构化字段为准。`engine_type` 只按引擎名的**首段精确查表**归一（云四段名取首段），不对整名做前缀推断。

**`engine_type` / `runtime_id` 过滤（Issue #6537）**：`engine_type` 接受 descriptor canonical 或展示别名（如 `aishell` → `hwcloud`），按该引擎 canonical+aliases 匹配 `agent_runtimes.name`：一段名等值命中，云四段名按首段（`name:%`）命中，`codearts` 不会吞 `codearts-acp`；未注册值按**字面量**匹配（`%`/`_` 不作通配符，SQL 侧 `ESCAPE '|'`）；`runtime_id` 按真实实例 id 精确匹配；二者与既有过滤条件 AND 组合，无引擎记录的事件被排除。

**`issue` 过滤（Issue #4162）**：按 `events.issue_id` 精确匹配，归一化规则 = strip → 去多余 `#` → 非空补 `#`：
- `123` / `#123` / `##123` → 均归一为 `#123`（存储侧 `#N` 与历史裸 `N` 行同口径命中）；
- **与 issues 视图同口径**：排除 `entity_type='pull_request'` 的 PR 关联事件（与 `issues detail.events_count` /
  `issues events.total` 完全一致，见 Issue #252）；PR 关联事件仍可经不带 `issue` 的全量列表查看；
- `#pr_<n>`（PR 订阅伪 ID）**原样透传**：`--issue "#pr_7"` 只命中 `issue_id="#pr_7"` 的事件，不混入 `#7`；
- 空（显式传空）或 `#0` → 返回空结果（`total=0`），不回退全量；
- 可与 `status`/分页叠加，`total` 与实际命中条数一致；同一 Issue 的 `--issue` 命中数恒等于 `issues events.total`。
- **`issue_number` 兼容别名（Issue #6027）**：`issue_number` 与 `issue` 归一化/过滤口径完全等价（与
  `issues` 组命名一致）。二者任传其一即可；同传且归一后不一致（如 `--issue 7 --issue_number 8`）→ **400**，
  不静默取其一。`--issue_number` 与 `--issue` 的过滤结果、`total` 恒等。

**`seq` 过滤（Issue #4162）**：按 `e.seq` 精确匹配（0/1 条命中），仅在 `repo_key` 候选授权集合内收敛（`tk_` 会话 token 仍受绑定仓库 403 限制）；与 `issue` 同时给出按 AND 组合，不一致返回空结果；精确取回时忽略分页偏移（`?seq=S&page=2` 仍返回该事件）。

**seq 作用域（`seq_scope=live`）**：本视图（及 `events detail`、`issues detail` / `issues events` 的 events 条目）返回的 `seq` 为**本部署 events 表的全局单调序号**（live 域），跨实例/跨环境不保证相同；archive（event.json 档案）pipeline 段的 seq **另属一个域**（`seq_source=archive`），不得与本地 events.seq 混淆或直接换算。

---

## GET /api/events/detail/{seq} — 事件详情（operation_id=events_detail）
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token 均可）

| Path | `{seq}` int |
| 出参 | Event 完整对象（含 payload、agent_logs、result、archive、`runtime_id`、`engine_type`、`task_id`、`seq_scope: "live"`） |
| archive | 结构化产出段 `{seq, agent, event_type, status, runtime, skill, output, logs}`；优先 `events.structured_output`，无则回退 event.json（weekly-05 起） |
| 返回 | 200；404 |
| CLI | `grape events detail --seq {seq} --json-out` |

> 引擎字段（Issue #6537）：`runtime_id` 为关联 runtimes 视图的真实 runtime id（对 `a2a_event` 同样生效）；解析链为 `agent_tasks.runtime_id` → 场景节点 `engine_runtime_ids` → `devops_agent_session.runtime_id` → `events.runtime` 实例名，因此场景/session 绑定事件在 detail 可能解析出实例、而 list 行（只取最新带 `runtime_id>0` 的任务）为 `null`。`engine_type` 为 descriptor canonical；顶层 `task_id` 与 `events list` 行字段一致，支持 seq ↔ task 双向查询。历史/未派发事件 `runtime_id=null`、`engine_type=""`，不报错。归因口径与过滤规则见 `events list` 的「引擎归因口径」。

> seq 作用域同 events list：`seq_scope=live` = 本部署 events 表全局单调序号（与 `events list --seq` 精确互查同源）；archive 段 seq 属另一序列域。
>
> **归因与超时终态（Issue #6573）**：`task`/`engine_instance` 反查只认与事件同仓库/同角色的任务，seq 借号（历史错位行指向他引擎任务）不再把另一引擎的任务/引擎回填到本事件；`timeout_failed` 的独立终态结论随 `failure_info` 落库，详情以顶层 `completion_reason=timeout` 暴露，与普通 `failed` 区分。

---

## GET /api/events/{seq}/thread — 事件对话线程（operation_id=events_thread）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{seq}` int |
| 出参 | `[{role, content, created_at}]` |
| 返回 | 200 |
| CLI | `grape events thread --seq {seq} --json-out` |

---

## DELETE /api/events/{seq}/knowledge/{scope} — 删除 Issue 知识（operation_id=events_knowledge_delete）

> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）。

| Path | `{seq}` / `{scope}` |
| 出参 | `{"ok": true}` |
| 返回 | 200；403 非 bot；400 |
| CLI | `grape events knowledge delete --seq {seq} --scope {scope} --json-out` |

---

## POST /api/events/{seq}/flow/reset （内部端点，无 operation_id 契约） — 流程重置

> scope：worker/内部端点（不走 /api/issues 契约标注）。请求头：`Content-Type: application/json`

请求体（FlowResetBody）：`{"to_stage": "vod"}`

| 出参 | `{"ok": true, "to_stage": "vod"}` |
| 返回 | 200；400 非关联 Issue 事件 |
| CLI | 无（内部/worker 端点，未在 CLI 暴露） |

---

## POST /api/events/{seq}/terminate — 终止事件（重派）（operation_id=events_terminate）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{seq}` int |
| 出参 | `{"ok": true}` |
| 返回 | 200 |
| CLI | `grape events terminate --seq {seq} --json-out` |

---

## POST /api/events/{seq}/redispatch — 重派事件（operation_id=events_redispatch）

> 适用终态：failed / cancelled（Issue #566：用户取消与失败同权支持重新派发）；卡死 running>10min 同样适用。
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token）；`tk_` 仅可重派自身会话相关事件（同仓且属于本会话任务或由其派生），不能清除自循环标记。

| Path | `{seq}` int |
| 出参 | `{"status": "redispatched", "event_seq": n, ...}` |
| 返回 | 200；409 重派失败 |
| CLI | `grape events redispatch --seq {seq} [--local_only 0/1] --json-out` |

---

## POST /api/events/{seq}/chat — 事件对话发送（operation_id=events_chat_send）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（ConversationMessage）：`{"message": "..."}`

| 出参 | agent 回复 |
| 返回 | 200 |
| CLI | `grape events chat send --seq {seq} --json '{"message":"..."}' --json-out` |

---

## POST /api/events/{seq}/chat/stream — 事件对话 SSE（operation_id=events_chat_stream）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| 出参 | SSE 流 |
| 返回 | 200 |
| CLI | `grape events chat stream --seq {seq} --json '{"message":"..."}'`（SSE，配合 --json-out 消费帧） |

---

## DELETE /api/events/{seq}/chat — 删除事件对话（清理线程）（operation_id=events_chat_delete）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

> Issue #100：清除该事件关联的对话消息（event_thread 记录删空）。

| Path | `{seq}` int |
| 出参 | `{"ok": true, "message": "对话已清理"}` |
| 返回 | 200 |
| CLI | `grape events chat delete --seq {seq} --json-out` |

---

## POST /api/events/{seq}/chat/submit — 事件对话异步提交（operation_id=events_chat_submit）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（ConversationMessage）：`{"message": "..."}`

> 提交对话查询到后台异步队列，返回 task_id；随后轮询 `GET /api/events/chat/task/{task_id}/status`。

| 出参 | `{"task_id", "seq", "status": "running"}` |
| 返回 | 200 |
| CLI | `grape events chat submit --seq {seq} --json '{"message":"..."}' --json-out` |

---

## GET /api/events/chat/task/{task_id}/status — 事件对话异步状态（operation_id=events_chat_task_status）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{task_id}` |
| 出参 | `{"task_id", "status": "processing/completed/failed/not_found", "result": "..."}` |
| 返回 | 200 |
| CLI | `grape events chat task status --task_id {task_id} --json-out` |

## GET /api/events/chat/task/{task_id}/stream — 事件对话异步流（operation_id=events_chat_task_stream）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{task_id}` |
| 出参 | SSE 流（回放历史 + 实时追帧） |
| 返回 | 200 |
| CLI | `grape events chat task stream --task_id {task_id}`（SSE） |
---

## POST /api/track/collect — 上报埋点批次（认证通道）
> scope（x-token-scope）：**dual**（按契约渲染，`get_current_user_or_api_key` 收录；`grape_` API Key / Web JWT / 会话 token 均可）
> operation_id：`track_collect`

> 调用方：grape-dsh / grape-kit / WebUI 的埋点上报。事件目录在服务端（未登记事件整批拒收），
> 客户端不得自造事件名；`feedback.*` / `machine.*` 只允许枚举与布尔 props。

| Body | `{"app": {"id", "channel", "version"}, "batch": [{"event_id", "name", "props", "ts"}]}`；`batch` 1~50 条，`event_id` 每条唯一（幂等键） |
| 出参 | 202 `{"accepted", "rejected", "app_id"}`；队列 ≥80% 时附 `{"sampled": true, "dropped": n}`；队列满 → 503 且可能只收部分 |
| 4xx | 400 `BAD_REQUEST` / `APP_REQUIRED`；403 `TOKEN_TYPE_NOT_ALLOWED`；413 `TOO_LARGE`；429 `RATE_LIMITED`；503 `OVERLOADED`（带 `retry_after`） |
| 去重 | 同一 `event_id` 重复上报由 `INSERT IGNORE` 吞掉，`accepted` 仍计客户端视角已接收 |
| 事件名 | 取 `src/domains/insight/track/catalog.py` 的 `EVENT_CATALOG`（如 `config.save`、`sys.heartbeat`、`ui.error`） |

## POST /api/track/voice — 上报声音正文（已下线，统一走 POST /api/feedback）
> scope（x-token-scope）：**dual**（`grape_` API Key / Web JWT；`tk_` → 403）
> operation_id：`track_voice`

> 用途：声音接入已下线，保留兼容路由；不再接收/写入声音正文，也不再作为建单来源。客户端统一改走 `POST /api/feedback`（传 `app_id` / `origin` / 必填 `repo_key`）。

| 出参 | 410 `{"code": "VOICE_INGEST_RETIRED", "message": "...", "replacement": "/api/feedback"}`；不写入数据库，不建单 |
| 4xx | 401 未认证；403 `TOKEN_TYPE_NOT_ALLOWED`（会话 token 不允许）；410 `VOICE_INGEST_RETIRED`（声音接入已下线） |

## POST /api/track/device-token — 为设备换取匿名上报令牌
> scope（x-token-scope）：**dual**（`grape_` API Key / Web JWT / 会话 token）
> operation_id：`track_device_token`

> 用途：客户端先换取令牌，再用它走 `/api/track/collect-anon`（匿名通道只收 pageview 与心跳）。

| Body | `{"device_id": "<客户端生成的随机标识>"}`；缺失 → 400 `DEVICE_ID_REQUIRED` |
| 出参 | 200 `{"device_token", "expires_in", "app_id"}`；令牌绑定 `app + device + 签发用户`，TTL 由 `GRAPE_TRACK_DEVICE_TTL_SEC` 控制（默认 86400s） |
| 4xx | 401 未认证；404 `NOT_ENABLED`（匿名通道未启用，`GRAPE_TRACK_DEVICE_KEY` 未配置）；429 `ISSUE_RATE_LIMITED`（同设备当日已签发） |
| 审计 | 落 `grape_t_obs_track_audit`（`device_token_issued`），只记绑定关系与 IP 哈希，不记令牌本身 |

> 说明：不进入 OpenAPI 契约的是 `POST /api/track/collect-anon`（凭据在请求体的
> device_token，无法用 `x-token-scope` 表达）与 `GET /api/track/health`（仅运维用），
> 见 `docs/track-ingest-budget.md`「两个不进契约的端点」。本端点（device-token）
> 本身**在契约内**（operationId `track_device_token`，scope `dual`）。
