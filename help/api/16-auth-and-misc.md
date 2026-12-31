# Auth / Dashboard / Pipeline / Search / 模板 / 飞书 Onboard / 组织审计接口

> 对外公开（openapi-full-coverage-design.md A/D 批收录），认证：`require_no_session_token`。
> scope（x-token-scope）：**全部 = user_only**（`grape_` API Key / JWT；`tk_` → 403）。

## 认证

### GET /api/auth/profile — 用户信息

> scope：user_only。支持 JWT 会话 / `grape_` API Key / `tk_` 会话 token（Issue #69）。

| 出参 | `{username, nickname, status: "online", managed_repos: [{key, full_name, is_admin}], gitcode_bound, github_bound}` |
| 返回 | 200；401 未认证 |

### POST /api/auth/logout — 登出

> scope：user_only。`token_version+1` 撤销所有 token + 清 cookie。

| 出参 | `{"message": "..."}` |
| 返回 | 200 |

> 注：`/api/auth/login`、`/api/auth/refresh`、OAuth 登录/回调为**无 Token 公共入口**，不收录契约（`help/api/openapi.json` 之外）。

---

## Dashboard 运维看板

### GET /api/dashboard/ops/overview — 运维概览

> scope：dual。

| Query | `repo`（可选） |
| 出参 | 实时运维指标（任务总量/成功/失败、引擎运行状态等聚合） |
| 返回 | 200 |

### GET /api/dashboard/ops/probe-now — 手动触发引擎探测

> scope：dual。需登录：组织成员可见。

| 出参 | `throttled`（防抖窗口内返回上次结果）/ `accepted`（后台线程异步探测） |
| 返回 | 200；401 未登录 |

### GET /api/dashboard/ops/error-logs/sources — 日志来源列表

> scope：dual。需登录：组织成员可见。

| 出参 | 主控 + 各 worker 日志来源列表 |
| 返回 | 200；401 未登录 |

### GET /api/dashboard/ops/error-logs — 错误/警告日志

> scope：dual。需登录：组织成员可见。

| Query | `limit` `level` `repo` `user_id` `source`（可选） |
| 出参 | 最近错误/警告日志条目 |
| 返回 | 200；401 未登录 |

### GET /api/dashboard/ops/timeline — 任务时序图

> scope：dual。需登录：组织成员可见。

| Query | `repo`（可选） |
| 出参 | 按 issue 分组的事件链 |
| 返回 | 200；401 未登录 |

### GET /api/dashboard/ops/a2a-health — A2A 健康检查

> scope：dual。需登录：组织成员可见。

| 出参 | server_base_url 可达性 + 最近 A2A 调用记录 |
| 返回 | 200；401 未登录 |

### GET /api/dashboard/{owner}/{repo} — 仓库看板

> scope：dual。权限：`check_repo_access` 当前用户可访问该仓库。

| Path | `{owner}` `{repo}` |
| 出参 | 仓库维度看板数据 |
| 返回 | 200；403 无仓库权限 |

---

## Observability 自定义看板（/api/obs/dashboards）

### GET/POST /api/obs/dashboards

> scope（x-token-scope）：**dual**（用户级 API Key / Web JWT / `tk_` 会话 token 三通道可用）

- **GET**：列出调用者可见的自定义看板（本人创建 + 平台默认 + 可见仓库级）；可选 query `?repo=` 过滤某仓库（operation_id=`obs_dashboards_list`；当前仅提供 HTTP API，无 `grape` CLI 子命令）。
- **POST**：新建看板，Body `{"name", "repo_key"?, "layout"}`（`layout` 为组件布局声明）；服务端做布局校验（非法布局 422 + 原因），不入库不落盘的中间态不存在——通过即建（operation_id=`obs_dashboards_create`；当前仅提供 HTTP API，无 `grape` CLI 子命令）。

| 返回 | 200（GET=看板数组 / POST=建好的看板对象）；422 布局校验失败 |

### GET/PUT/DELETE /api/obs/dashboards/{dashboard_id}

> scope（x-token-scope）：**dual**（用户级 API Key / Web JWT / `tk_` 会话 token 三通道可用）

- **GET**：取单份看板；不可见（非本人 / 无仓库权限 / 已删）→ 404（operation_id=`obs_dashboards_get`）。
- **PUT**：改看板 name/layout；仅创建者或仓库管理员可改，**平台默认看板不可改**（operation_id=`obs_dashboards_update`）。
- **DELETE**：软删除；仅创建者或仓库管理员（operation_id=`obs_dashboards_delete`）。

| Path | `{dashboard_id}` 看板 id |
| 返回 | 200；404 不可见/不存在；403 非创建者且非仓库管理员 |

### POST /api/obs/dashboards/generate — 自然语言生成看板布局（tier 2，异步）

> scope（x-token-scope）：**dual**（用户级 API Key / Web JWT / `tk_` 会话 token 三通道可用）
> operation_id=`obs_dashboards_generate`；当前仅提供 HTTP API，无 `grape` CLI 子命令。

Body `{"request", "repo_key"?}`：本地 LLM（hermes CLI）把自然语言请求转成**限定在调用者可见指标目录内**的布局声明。端点同步完成请求校验后立即返回 202（不等待生成子进程），生成在后台执行；客户端轮询下方的任务端点取结果。生成的布局必须通过与手工保存**完全相同**的服务端校验，失败在轮询端点返回 422（含原因，前端回落手工编辑器）。本端点**不落库**——客户端先预览，再经 `POST /api/obs/dashboards` 保存。

| 返回 | 202 `{job_id, status:"running", route:{method,path}}`；422 请求校验/引擎配置失败；429 生成任务繁忙；500 内部失败 |

### GET /api/obs/dashboards/generate/jobs/{job_id} — 轮询生成任务

> scope（x-token-scope）：**dual**（用户级 API Key / Web JWT / `tk_` 会话 token 三通道可用）
> operation_id=`obs_dashboards_generate_job`；当前仅提供 HTTP API，无 `grape` CLI 子命令。

| Path | `{job_id}` 生成任务 id |
| 返回 | 200 `{job_id, status:"running"}` 或 `{job_id, status:"done", result:{name, repo_key, layout}}`；422 生成/校验失败（含原因）；403 非创建者；404 任务不存在；500 生成执行失败 |

### GET /api/obs/q/metrics/catalog — 指标目录（可见性过滤）

> scope（x-token-scope）：**dual**（用户级 API Key / Web JWT / `tk_` 会话 token 三通道可用）
> operation_id=`obs_metrics_catalog`；当前仅提供 HTTP API，无 `grape` CLI 子命令。

枚举调用者可绑定到看板组件的指标：支持的维度（dims）、单位、聚合方式、可视化建议与可见性。管理员级指标（平台运维）仅组织 owner/admin 可见。目录**不含数据**，行级鉴权在查询时进行。

| 返回 | 200 指标目录数组 |

### GET /api/obs/tasks/{task_id}/events — 单任务 AG-UI 事件流（SSE）

> scope（x-token-scope）：**dual**（用户级 API Key / Web JWT / `tk_` 会话 token 三通道可用）

把任务的 `task_messages` 行按 AG-UI 1.0 事件流经 SSE 推送；鉴权同任务详情页（任务不可见 → 404）。断线重连带 `Last-Event-ID` 请求头（或兼容 query `last_event_id`，最后收到的 seq）即可增量续传；任务到达终态以 `RUN_FINISHED` 事件收尾（operation_id=`obs_task_events_sse`）。

| Path | `{task_id}` 任务 id |
| 返回 | 200 `text/event-stream`；404 任务不可见 |

---

## Pipeline 流水线

### GET /api/pipeline/{owner}/{repo} — 仓库流水线路线图

> scope：user_only。权限：`check_repo_access`。

| Path | `{owner}` `{repo}` |
| 出参 | 该仓库 pipeline 路线图（阶段/节点/事件）。条目含 `statuses` 数组——与 nodes 一一对应的**节点状态数值码**：0=pending 1=running 2=completed 3=failed 4=cancelled 5=skipped（由 `compute_node_statuses` 统一计算，与流水线菜单页同源） |
| 返回 | 200；403 无仓库权限 |

> 与 `GET /api/issues/{owner}/{repo}/{number}/pipeline`（Issue 维度，dual）的差异：本接口为**仓库全局**流水线视图；Issue 维度接口的 `node_status` 同一套数值码（见 help/api/11-issues.md「节点状态」说明）。

---

## Search 全局搜索

### GET /api/search — 全局搜索

> scope：user_only。

| Query | 参数 | 类型 | 必填 | 说明 |
|------|------|------|:---:|------|
| `q` | string | ✅ | 搜索关键字（≥1 字符） |
| `type` | string | 否 | `all`（默认）/ `event` / `repo` / `agent` |

| 出参 | `{events: [], repos: [], agents: []}`（仅当前用户有权限访问的仓库事件） |
| 返回 | 200；504 `{code: "search_timeout", message, timeout_seconds, scope}`（事件/智能体搜索超时，受 `SEARCH_TIMEOUT_SECONDS` 约束） |

> **Issue #7793**：事件、仓库与智能体结果受 `SEARCH_MAX_RESULTS` 上限约束（默认 100）；事件搜索保持 seq 倒序前 10 行候选窗口（可被 `SEARCH_MAX_RESULTS` 进一步压低）；MySQL 侧全文检索使用 ngram parser 并在候选集上叠加精确 LIKE 校验。

---

## Project Templates 项目模板

### GET /api/project-templates — 模板分类列表

> scope：user_only。

| 出参 | `{categories: [...]}`（模板分类） |
| 返回 | 200 |

### GET /api/project-templates/{template_id}/readme — 模板 README

> scope：user_only。

| Path | `{template_id}` string |
| 出参 | `{content, source: local|git|gitcode|github}`（git 源按模板配置从 GitCode/GitHub API 拉取） |
| 返回 | 200；404 模板不存在 |

### GET /api/project-templates/{template_id}/preview — 模板预览 HTML

> scope：user_only。

| Path | `{template_id}` string |
| 出参 | `{content, source}`（local 模板读 `examples/{id}/preview.html`） |
| 返回 | 200；404 模板不存在 |

### POST /api/project-templates/create — 一键创建项目

> scope：user_only。

请求头：`Content-Type: application/json`

请求体（CreateTemplateRequest）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `template_id` | string | ✅ | 模板 id |
| `repo_name` | string | 否 | 目标仓库名 |

> 流程：建仓库 → 写模板文件 → 自动托管 → 应用开发场景。

| 出参 | `{full_name, repo_key, provider, webhook_id, hosted, error_code, step, host_warning, onboarding, pushed_to, scene_id, message}`（Issue #8357 起含自动托管结构化结果：`hosted`/`error_code`/`step`/`host_warning`） |
| 返回 | 200/201；400 未配平台 token（`TOKEN_NOT_BOUND`）；404 模板不存在。`host_repo` 自动托管失败不在本接口抛错：仓库已创建时仍返回 200，`hosted=false` 且 `error_code`/`step`/`host_warning` 给出失败步骤与原因（如 `PERMISSION_DENIED` / `RATE_LIMITED` / `REPO_CREDENTIAL_REJECTED` / `WEBHOOK_URL_NOT_CONFIGURED` / `REPO_CLAIM_PROBE_UNAVAILABLE`） |

---

## Feishu Onboard 飞书扫码建应用（RFC 8628）

> 流程：`start` → 前端轮询 `status`（拿 `qr_url` 展示二维码）→ 用户扫码确认 → `connected`。

### POST /api/feishu/onboard/start — 创建扫码任务

> scope：user_only。

请求头：`Content-Type: application/json`

请求体（StartBody）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `bot_type` | string | ✅ | `chat_bot`（默认）/ `vod_bot` |
| `repo_key` | string | vod_bot 时必填 | 绑定仓库（`owner/repo`） |

| 出参 | `{"task_id", "status": "pending"}` |
| 返回 | 200；400 bot_type 非法 / vod_bot 缺 repo_key；409 已有进行中任务 |

### GET /api/feishu/onboard/status — 查询扫码任务状态

> scope：user_only。

| Query | `task_id`（必填） |
| 出参 | `{task_id, status (pending|waiting_confirm|connected|failed), qr_url, expire_in, app_id, app_secret_exists, error}` |
| 返回 | 200；403 非本人任务；404 任务不存在 |

### POST /api/feishu/onboard/cancel — 取消扫码任务

> scope：user_only。

请求头：`Content-Type: application/json`

请求体（CancelBody）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `task_id` | string | ✅ | 待取消任务 |

| 出参 | `{"message", "status"}`（connected/failed 任务幂等返回「无需取消」） |
| 返回 | 200；404 任务不存在 |

---

## 组织审计

### GET /api/orgs/{org_id}/audit — 查询组织审计日志（Issue #2260）

> scope：user_only。权限：仅组织 owner/admin；member 与非成员 403。

| Path | `{org_id}` 组织 ID |
| Query | `event_type`（事件名或前缀，如 `org_repo_bind` / `org_repo_` / `org_dispatch_`；空=全部组织相关事件）、`limit`（默认 50，最大 200，越界夹取）、`offset`（默认 0，负数夹取为 0）、`since`（`YYYY-MM-DD` 或 `YYYY-MM-DD HH:MM:SS`，含边界） |
| 出参 | `{items: [{id, seq, event_type, user_id, operator_id, ip, detail, created_at}], total, limit, offset}`：`items` 按 `id` 倒序，`detail` 递归脱敏（敏感键 → `[REDACTED]`，正文键剔除，超出深度上限的子树整棵丢弃），`total` 为全量匹配数 |
| 返回 | 200；400 `INVALID_SINCE`（格式非法或含时区）；404 `ORG_NOT_FOUND`；403 `PERMISSION_DENIED`（含 `tk_` 会话凭据） |

> 事件白名单固定为组织相关事件（`org_repo_*` / `org_context_*` / `org_knowledge_*`）与跨仓下派事件（`dispatch_*` / `target_*`）；`org_dispatch_` 是下派事件的语义别名。`org_provision_` 当前无对应审计写入，返回空页。日志本身不可变（哈希链），接口只读。

---

## 错误返回（全端点通用）

| 码 | 场景 |
|----|------|
| 400 | 参数缺失/校验失败 |
| 401 | 未认证 / token 无效 |
| 403 | `tk_` 不适用（user_only）+ 仓库无权限 |
| 404 | 资源不存在 |
| 409 | 进行中任务冲突 |

```json
{"detail": {"code": 404, "message": "Not Found"}}
```

---

## 组织管理（/api/orgs）

> 组织上下文、关联仓库、仓库地图、跨仓下派、组织知识与审计。
> 认证与 scope 以 OpenAPI 的 `security` / `x-token-scope` 为准；组织成员/管理员校验由服务端执行。

### GET /api/orgs — orgs_list

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs — orgs_create

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

错误码：

- `409 ORG_SLUG_EXISTS`：slug 已存在（不会再与「写库失败」混用同一个 409）；
- `500 ORG_CREATE_FAILED`：组织写库失败。组织行与 provisioning 初始状态/仓库选项
  在同一条 INSERT 写入，失败不会留下 `provision_status=NULL` 的半成品。

### GET /api/orgs/repo-namespaces — orgs_repo_namespaces

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/search/users — orgs_search_users

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### DELETE /api/orgs/{org_id} — orgs_delete

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id} — orgs_detail

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### PUT /api/orgs/{org_id} — orgs_update

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/context — org_context_list

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/context — org_context_create

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### DELETE /api/orgs/{org_id}/context/{ctx_id} — org_context_delete

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/context/{ctx_id} — org_context_get

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### PUT /api/orgs/{org_id}/context/{ctx_id} — org_context_update

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/context/{ctx_id}/deprecate — org_context_deprecate

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/context/{ctx_id}/publish — org_context_publish

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/dispatches — org_dispatches_list

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/dispatches — org_dispatches_create

> scope：`dual`

`join_policy` 取以下值：

- `qa_all_success`（默认）：全部目标 `completed` 才收口；
- `all_success`：`qa_all_success` 的别名，单目标口径由 `done_when` 决定；
- `none_failed_min_one_success`：至少一个目标成功且无终态失败即收口；
- `all_terminal`：全部目标终态即收口（全 failed/cancelled → failed，部分失败 → partial_failed，其余 → needs_review）。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/dispatches/{dispatch_id} — org_dispatches_detail

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/dispatches/{dispatch_id}/cancel — org_dispatches_cancel

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/dispatches/{dispatch_id}/context — org_dispatches_context

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`：
`403 ORG_DISPATCH_FORBIDDEN`（不可见）、`404 ORG_DISPATCH_NOT_FOUND`（批次不存在）。
快照未生成时仍返回 200，由 `degraded`/`warnings` 表达不可用。

### GET /api/orgs/{org_id}/dispatches/{dispatch_id}/context/files — org_dispatches_context_file

> scope：`dual`

`path`（必填）为快照 manifest 相对路径，返回该文件的正文与读取状态（`missing`/`reason`）。
该端点是组织成员的内部读取口，暂未在 grape CLI 开放对应命令；CLI 侧读取整批
`/context`（其出参已含 `files_meta`）。
参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`：
`403 ORG_DISPATCH_FORBIDDEN`（不可见）、`404 ORG_DISPATCH_CONTEXT_FILE_NOT_FOUND`
（批次或文件不存在）、`410 ORG_CONTEXT_SNAPSHOT_UNAVAILABLE`（快照未生成）。

### POST /api/orgs/{org_id}/dispatches/{dispatch_id}/targets/{repo_key}/retry — org_dispatches_target_retry

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/dispatch/scene-catalog — org_dispatches_scene_catalog

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/knowledge — org_knowledge_list

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/knowledge — org_knowledge_create

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### DELETE /api/orgs/{org_id}/knowledge/{knowledge_id} — org_knowledge_delete

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/knowledge/{knowledge_id} — org_knowledge_get

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### PUT /api/orgs/{org_id}/knowledge/{knowledge_id} — org_knowledge_update

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/knowledge/{knowledge_id}/archive — org_knowledge_archive

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/knowledge/{knowledge_id}/deprecate — org_knowledge_deprecate

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/knowledge/{knowledge_id}/publish — org_knowledge_publish

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/leave — orgs_leave

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/personal-owner — orgs_personal_owner_get

> scope：`user_or_admin`（个人空间 owner 或平台管理员可访问）
> CLI：未开放（内部 Web 端点，operation_id=`orgs_personal_owner_get`）。

查询个人空间 owner 角色与 `personal-owner` 绑定状态，供设置页权限区展示恢复入口。

| 出参 | `{org_id, is_personal, owner_id, has_owner_role, has_personal_owner_binding, needs_restore, can_restore}` |
| 返回 | 200；400 `ORG_NOT_PERSONAL`；403 `PERMISSION_DENIED`；404 组织不存在 |

### POST /api/orgs/{org_id}/personal-owner/restore — orgs_personal_owner_restore

> scope：`user_or_admin`（个人空间 owner 或平台管理员可执行）
> CLI：未开放（内部 Web 端点，operation_id=`orgs_personal_owner_restore`）。

幂等恢复个人空间 owner 的成员角色与 `personal-owner` 绑定；已是完整状态时不重复写入。

| 出参 | `{ok, restored, ...status}` |
| 返回 | 200；400 `ORG_NOT_PERSONAL` / `PERSONAL_OWNER_MISSING`；403 `PERMISSION_DENIED`；404 组织不存在 |

### GET /api/orgs/{org_id}/members — orgs_members_list

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/members — orgs_members_add

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### DELETE /api/orgs/{org_id}/members/{user_id} — orgs_members_remove

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### PATCH /api/orgs/{org_id}/members/{user_id} — orgs_members_update

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/transfer-owner — orgs_transfer_owner

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/provision — orgs_provision_get

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### PUT /api/orgs/{org_id}/provision/repo — orgs_provision_manual_bind

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/provision/retry — orgs_provision_retry

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/provision/upgrade — orgs_provision_upgrade

> scope：`user_only`

一键升级历史组织：补齐组织仓库、组织场景、分支与仓库地图分析自动化。
仅 owner/admin 可调用；不删除成员、关联仓库或历史数据。个人组织返回 400。
返回 `upgrade_required` / `upgrade_started` / `already_upgraded`；建仓与托管异步执行，
`provision_status` 可经 `GET /api/orgs/{org_id}/provision` 轮询。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### PUT /api/orgs/{org_id}/repos/{repo_key}/branch — org_repos_branch_update

> scope：`user_only`

更新关联仓库的分析分支。分支变化会同步组织上下文并触发仓库地图重新分析；
组织仓库（`is_org_repo=true`）不允许修改，返回 400。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repo-map — org_repo_map_list

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repo-map/analyze — org_repo_map_analyze_all

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repo-map/recall — org_repo_map_recall

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repo-map/summary — org_repo_map_summary

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repo-map/sync — org_repo_map_sync

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repo-map/{repo_key} — org_repo_map_detail

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repo-map/{repo_key}/analyze — org_repo_map_analyze_one

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repos — org_repos_list

> scope：`dual`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repos — org_repos_bind

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repos/available — org_repos_available

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repos/batch — org_repos_bind_batch

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### DELETE /api/orgs/{org_id}/repos/{repo_key} — org_repos_unbind

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repos/{repo_key}/transfer — org_repos_transfer

> scope：`user_only`

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

## 组织 OV 凭据格子（/api/orgs/{org_id}/ov-credentials）

### GET /api/orgs/{org_id}/ov-credentials — orgs_ov_credentials_list

> scope：`user_only`

列出本组织全部 OV 凭据格子（user_id×org）。只回存在性 / base_url / 时间戳等元数据，凭据明文与 vault 句柄永不返回。仅组织管理员可见。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### PUT /api/orgs/{org_id}/ov-credentials/{user_id} — orgs_ov_credential_put

> scope：`user_only`

为成员（含本人）配置/重置 OpenViking 凭据。明文经统一凭据库入库（全系统唯一持明文处，不落明文文件），格子行只存 vault 句柄；重置同格时句柄引用稳定。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### DELETE /api/orgs/{org_id}/ov-credentials/{user_id} — orgs_ov_credential_delete

> scope：`user_only`

吊销一格（user_id×org）：格子行与 vault 明文行同事务删除，吊销台账落一笔；执行期兑换每次实时解析、无缓存副本——吊销即刻生效、不可复活。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

## 组织仓库分析（/api/orgs/{org_id}/repo-analysis）

### GET /api/orgs/{org_id}/repo-analysis/targets — org_repo_analysis_targets

> scope：`dual`

列出组织内可用于 AI 分析的仓库目标（含可分析性判定），组织看板与 CLI 共用。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repo-analysis/context/{repo_key} — org_repo_analysis_context

> scope：`dual`

取某仓库的组织上下文快照（成员/项目/仓库关系），供组织分析流水线拼提示词。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repo-analysis/run — org_repo_analysis_run

> scope：`user_only`

发起一次组织分析（异步）：落分析任务并派发，返回 task_id；进度用 status 端点查。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repo-analysis/status — org_repo_analysis_status

> scope：`dual`

查组织分析任务进度（排队/执行/完成/失败），失败回原因，不吞异常。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repo-analysis/automation/ensure — org_repo_analysis_automation_ensure

> scope：`user_only`

确保组织分析自动化已配置（定时任务/流水线挂点幂等创建）。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### GET /api/orgs/{org_id}/repo-analysis/docs — org_repo_analysis_docs

> scope：`dual`

列出组织分析产出文档（设计说明/报告）及索引。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。

### POST /api/orgs/{org_id}/repo-map/{repo_key}/ai-result — org_repo_map_ai_result

> scope：`dual`

接收某仓库的 AI 仓库地图生成结果（写入组织仓库地图，供看板可视化）。

参数与响应字段以 `/openapi.json` 为准；组织类错误返回 `detail.error_code`。


---

### DELETE /api/auth/bind/{provider} — 解绑平台身份（operationId: unbind_provider_api_auth_bind__provider__delete）

> scope：dual（`grape_` API Key / Web JWT / 会话 token）。删除当前用户在该平台的绑定身份。

| 入参 | `{provider}` `{confirm=false}`（存在受影响仓库时须二次确认） |
| 出参 | `{"message": str, "bindings": list[str], "affected_repos": int, "partial": bool}` |
| 返回 | 200；400（不支持的平台 / 至少保留一种登录方式）；404 无绑定；409（该平台下有正在使用的仓库，`need_confirm=true`） |

---

### GET /api/obs/events/failed-result-gap — 失败事件空结果占比（跨仓，operationId: obs_events_failed_result_gap）

> scope：dual（用户级 API Key / Web JWT / 会话 token）。

| 出参 | `{"total_failed", "empty_result", "legacy", "with_diag", "empty_ratio", "legacy_ratio", "diagnosed_ratio", "samples"}` |
| 返回 | 200 |
