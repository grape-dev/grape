# Tasks 接口（/api/tasks）— Agent 执行实例动作

> `/api/tasks` 现仅承载「Agent 执行期动作」类接口；用户侧的**需求列表与操作接口都在 `/api/issues`**
> （见 [11-issues.md](11-issues.md)）。
>
> | 端点 | 语义 | 认证 |
> |------|------|------|
> | `POST /api/tasks/notify` | Agent 分配/换人/接管通知 | `tk_` 会话 token（仅 `GRAPE_SESSION_TOKEN`） |
> | `POST /api/tasks/complete` | Agent 完成一次执行实例 | dual（三通道） |
> | `GET /api/tasks/current` | Agent 自省当前任务详情（执行实例 + issue + 事件） | `tk_`（session_only） |
> | `POST /api/tasks/commit-binding` | 写入任务提交绑定（workspace/sha 三元组，CAS） | dual（会话 token / 用户级，#6158） |
> | `GET /api/tasks/commit-binding` | 权威读回任务提交绑定（unverified 带根因） | dual（会话 token / 用户级，#6158） |

---

## POST /api/tasks/notify — 任务分配/通知

> scope（x-token-scope）：**session_only**（仅 `tk_`；API Key / JWT → 403）。
> CLI：`grape tasks notify`（2026-09-16 起进契约，命令名 ≠ 路径，见 README「CLI 命令映射」）。

> 调用方：issue 系列技能（issue/issue、vod/repo-onboarding 等）在分配/换人/接管时调用。
> 认证：`Authorization: Bearer <tk_ 会话 token>`——**仅支持 `GRAPE_SESSION_TOKEN`**，仓库作用域必须与
> `repo_key` 匹配（Agent 执行期由系统注入 `$GRAPE_SESSION_TOKEN`，见 event_pipeline 签发）。
> ⚠️ **不再支持 `BOT_GITCODE_TOKEN`**：若使用 `BOT_GITCODE_TOKEN` 调用，返回 **403 token 无效**。
> 也**不接受** `grape_` API Key / WebUI JWT（契约标 session_only + 服务端体内强制）。

请求体（TaskNotifyBody）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `assignee` | string | ✅ | 责任人（人或葡萄机器人） |
| `repo_key` | string | ✅ | 仓库 |
| `issue_number` | int | ✅ | Issue 编号 |
| `task_description` | string | 否 | 任务描述 |

出参：

```json
{"ok": true, "issue_id": 5, "task_id": 5, "conversation_id": "uuid", "message": "任务已创建并通知责任人"}
```

> `issue_id`（=`task_id` 兼容别名）为需求卡片 id（issue.id）；bot_takeover 返回 `{"ok":true,"issue_id":0,"task_id":0,...}`。

返回：200；400 责任人未注册平台；401 未认证/无效 token（契约依赖层）；**403 非 `GRAPE_SESSION_TOKEN` 或仓库作用域不匹配（含 `BOT_GITCODE_TOKEN`）**；404 仓库未托管；bot_takeover 场景返回 `{"ok":true,"task_id":0,"message":"任务已由 ... 接管"}`。

---

## POST /api/tasks/awaiting-input — ⚠️ 已迁移

> **已迁移至 `POST /api/issues/{issue_id}/awaiting-input`**（`grape issues awaiting-input`，见 `11-issues.md`）：
> awaiting-input 只修改 issue 状态、与任务生命周期正交（单信号），归属澄清三件套。旧路径现返回 **410 Gone**。

---

## POST /api/tasks/complete — 任务自报完成（grape CLI tasks complete，Event 执行实例）

> CLI：`grape tasks complete`（operation_id=`tasks_complete`，命令名 ≠ 路径，见 README「CLI 命令映射」）。

请求头：`Content-Type: application/json`

请求体（TaskSelfCompleteBody）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `task_id` | string | 会话 token 时可省 | 会话 token（`tk_`）下由 token 自动定位（`session_key`）；JWT/API Key 必填 |
| `result_text` | string | 非结构化时为 ✅ | 结论/动作/产出摘要（写入事件 result），未结构化时兜底为「任务自报完成…」 |
| `next_step` | string | 否 | 路由/后续动作枚举：空串 / `a2a_coding` / `cross_scene_handoff` / `reply_comment` / `a2a_need_clarify` / `wait_for_dispatch` / `done` / `a2a_<agent>`；非法值返回 422（含字段与 `allowed_values`），不得在 `next_step` 写状态 |
| `actions` | string[] | 否 | 动作清单（如 `["修改代码修复审查意见", "grape git push 分支", "在 PR #N 评论告知重新审查"]） |
| `conclusion` | string | 否 | 结论（如「已按审查意见完成哪些修复，测试结果，待 QA 重新审查」） |
| `artifacts` | string[] | 否 | 产出/标识（如 `["PR #N 评论", "commit xxxxxx"]`） |
| `issue_summary` | string | 否 | 一句话摘要（如「已按审查意见修复 \| 修改摘要 \| 待重新审查」） |
| `verdict` | string | 否 | 结构化裁断枚举：`pass` / `pass_with_mustfix` / `blocked` / `fail` / `skipped` / `infra_error` / `policy_blocked`；兼容旧调用，缺省不强制 422；新契约推荐显式 verdict；阻塞值落 `blocked` 态并阻断自动进入 `pending_review`，保留 `blocked_reason` / `resume_entry` |
| `blocked_reason` | string | 否 | 阻塞原因；阻塞 verdict 时写入结构化结果与事件/等待记录 |
| `resume_entry` | string | 否 | 恢复入口（缺省 `awaiting_input`）；阻塞 verdict 时写入结构化结果与等待记录 |
| `issue_number` | int | 外部上报时 ✅ | Issue 编号（Issue #2792：外部执行结论上报入口，用户态、无 task_id） |
| `node` | string | 外部上报时 ✅ | 节点标识（`vod`/`issue`/`coding`/`qa`/`sre`），结论写成该节点的对应事件 |
| `repository` | string | 外部上报时 ✅ | `owner/repo` 或 `repo_key`；Issue 号逐仓唯一，必须显式指定仓库 |
| `session_id` | string | 否 | 外部执行会话标识；缺省按调用者身份归并，用于 `(issue, node, session)` 幂等 |

> 结构化示例（agent 收尾 `grape tasks complete --json`）：
> ```json
> {
>   "actions": ["修改代码修复审查意见", "grape git push 分支", "在 PR #N 评论告知重新审查"],
>   "conclusion": "已按审查意见完成哪些修复，测试结果，待 QA 重新审查",
>   "artifacts": ["PR #N 评论", "commit xxxxxx"],
>   "next_step": "a2a_coding",
>   "issue_summary": "已按审查意见修复 | 修改摘要 | 待重新审查"
> }
> ```
> 传入结构化字段后，服务端组装为结构化 `result_text`（含 `actions`/`conclusion`…），供事件对话与结构化解析识别；不传则用 `result_text` 原文。

| 项 | 值 |
|----|-----|
| 出参 | `{"ok": true, "task_id": "t_xxx", "status": "completed", "enriched": "attached"}`；终态幂等返回 `already: true`；流未结束时 `status` 为当前执行态且带 `pending_finalize: true`（自报已记录，等待引擎流结束收敛） |
| 返回 | 200；401 未认证；400 缺 task_id；403 作用域不匹配/非本人托管仓库；404 任务不存在；422 非法 `next_step`/`verdict`（含 `field` 与 `allowed_values`） |

> 单信号语义（`stream-end-finalize-single-signal-design.md`）：`tasks complete` = 记录**权威结构化结论**（产物），
> **终态由引擎流结束定案**（`finalize_by_stream_end`）。若流结束已先定案（completed/failed）且本次自报在会话
> token 宽限窗（`SESSION_TOKEN_REVOKE_GRACE=180s`）内到达 → 幂等补挂结构化产出（`enriched`）/ 受控提升
> （`promoted`，仅限 no-output 占位失败）；不再区分普通/自报技能，不再等双信号。

> 会话 token：任务 id 由 `session_key` 自动定位（M2 以 task_id 签发），agent 收尾直接
> `grape tasks complete --json '{"result_text":"...","next_step":"a2a_coding"}'`，无需 `--task-id`。

### 外部执行结论上报（Issue #2792，无 task_id 的用户态入口）

外部执行者（用户或本机 `tk_` 会话在 GitCode 上完成 Spec/标签/负责人/QA 审查）没有
Grape 执行实例，用 JWT / API Key 携带 `issue_number` + `node` + `repository`
（+ 结论字段）调用本端点，**结论写成该节点的对应事件**，不创建/不改变任何执行实例：

```json
{
  "repository": "owner/repo",
  "issue_number": 2792,
  "node": "issue",
  "conclusion": "Spec 已确认，标签/里程碑/负责人已就绪",
  "artifacts": ["评论 #201190348"],
  "session_id": "sess-ext-1"
}
```

| 项 | 值 |
|----|-----|
| 落库事件 | `event_type=a2a_event`、`agent_type=<node>`、`source=external`、`status=completed`、`payload.external=true` |
| 幂等键 | `(issue, node, session)` 派生 `external-…`，撞键返回既有 seq（`already: true`），**不覆盖终态结论** |
| 出参 | `{"ok": true, "external": true, "already": false, "seq": 123, "issue_number": 2792, "node": "issue", "session": "sess-ext-1", "task_id": 7, "status": "completed", "source": "external"}` |
| 返回 | 200；400 缺 task_id / 缺 repository / 缺 node；403 非本人托管仓库（防 IDOR）；500 事件落库失败 |

> 判定顺序：会话 token 优先（按 `session_key` 收尾执行实例，即便带了 issue/node 也不转外部上报）；
> JWT/API Key 有 `task_id` 时走原自报收尾；无 `task_id` 且 `issue_number`+`node` 齐全才走外部上报。

---

## GET /api/tasks/current — 获取当前任务详情（Agent 执行期自省）

> CLI：`grape tasks current`（operation_id=`tasks_current`）。

> 调用方：Agent 执行期（`$GRAPE_SESSION_TOKEN`）。认证：**仅 `tk_` 会话 token**（scope=session_only）；
> `grape_` API Key / WebUI JWT → **403**。`session_key` 自动定位当前执行实例，客户端零入参。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅 `tk_`；API Key / JWT → 403） |
| 入参 | 无（`session_key` 自动定位） |
| 出参 | `{task: {id, status, agent_type, skill, event_seq, result_text, errors, exit_code, 时间, repo_key, issue: {id, issue_number, title, assignee, stage, status, scene_id, url}, events_count, latest_event, events_read_error?}}` |
| 返回 | 200；401 未认证；403 非 session / 仓库作用域不匹配；404 任务不存在 |

> - **`issue`**：关联需求（`agent_tasks.issue_id` → `issue` 表）；`url` 为 GitCode/GitHub 该 issue 链接。
> - **`latest_event`**：`events` 表按 `repo_key + #issue_number` 的最新事件（seq 升序末条）。
> - **不含 `prompt`**：prompt 是指令/知识性内容，Agent 在 Worker 工作区已可读，服务端不下发。
> - **`events_read_error`（Issue #4162）**：事件聚合读失败时 `events_count` 仍为 0，但同时带
>   `events_read_error: true`——区分「确实没有事件」与「本次读不到事件」（与 `issues list/detail/pipeline` 同标识）。

## POST /api/tasks/commit-binding — 写入任务提交绑定（workspace/sha 三元组，CAS）

> CLI：暂无对应命令（Worker/控制面写入；`operation_id=tasks_commit_binding_write`）。Issue #6158。

> 调用方：认领/建树成功后的 Worker 或控制端。认证：dual——Worker 会话 token（`tk_`，task_id 自动取
> `session_key`）或用户级 `grape_` API Key / WebUI JWT（须显式 `task_id`，且仓库在托管范围内）。
> 仓库作用域必须与任务归属 `repo_key` 匹配（`require_repo_access`）。

| 项 | 值 |
|----|-----|
| 入参（body） | `task_id`、`workspace_id`（必填）、`task_sha`、`head_ref`、`base_ref`、`repo_key`（须与任务归属一致）、`expected_old_sha`（CAS 基准；首写传空串） |
| 出参 | `{ok, binding: {task_id, repo_key, workspace_id, task_sha, head_ref, base_ref}, runtime_binding, runtime_binding_reason, runtime_binding_recovery}` |
| 返回 | 200 写入成功；400 入参无效（`error_code=COMMIT_BINDING_INVALID`）；401/403 认证/作用域；404 任务不存在；409 CAS 冲突；503 读回失败 |

> - **CAS**：`expected_old_sha` 与当前已记录 `task_sha` 不一致 → 409 +
>   `error_code=COMMIT_BINDING_CONFLICT`（含 `current_task_sha`，调用方重读后重试）。
> - **审计**：写入成功与冲突被拒均落 `log_audit`（`task_commit_binding_set` /
>   `task_commit_binding_conflict`）；审计失败仅告警不阻断。
> - **数据表**：`grape_t_task_commit_bindings`（runtime 域）。

## GET /api/tasks/commit-binding — 权威读回任务提交绑定

> CLI：暂无对应命令（`operation_id=tasks_commit_binding_read`）。Issue #6158。

> 调用方：Worker/控制端核验。认证：同 POST（会话 token 可零参自动定位当前任务）。

| 项 | 值 |
|----|-----|
| 入参 | query `task_id`（会话 token 可省略，取 `session_key`） |
| 出参 | `{task_id, repo_key, workspace_id, task_sha, head_ref, base_ref, runtime_binding, runtime_binding_reason, runtime_binding_recovery}` |
| 返回 | 200；401/403；404 任务不存在；503 DB/连接故障（`error_code=COMMIT_BINDING_READ_ERROR`，可重试） |

> - **不静默返回 null**：绑定缺失/工作区缺失/缺 task_sha 时返回 `runtime_binding=unverified`
>   + 可区分根因（`runtime_binding_reason`）与恢复路径（`runtime_binding_recovery`）。

---

> 迁移索引：原 `/api/tasks/{task_id}/*` 用户操作端点已迁至 `/api/issues/{issue_id}/...`（见 11-issues.md）；
> CLI 轮询状态改用 `GET /api/issues/{issue_id}/status`。
> `POST /api/tasks/close`、`POST/DELETE /api/tasks/attachments/pre-upload*` 已移除——
> 附件统一走 `/api/issues/{issue_id}/attachments`；Issue 关闭由平台 webhook 自动收尾。