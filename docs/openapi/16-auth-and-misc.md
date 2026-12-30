# Auth / Dashboard / Pipeline / Search / 模板 / 飞书 Onboard 接口

> 对外公开（openapi-full-coverage-design.md A/D 批收录），认证：`require_no_session_token`。
> scope（x-token-scope）：**全部 = user_only**（`grape_` API Key / JWT；`tk_` → 403）。

## Auth 认证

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

### GET /api/dashboard/{owner}/{repo} — 仓库看板

> scope：dual。权限：`check_repo_access` 当前用户可访问该仓库。

| Path | `{owner}` `{repo}` |
| 出参 | 仓库维度看板数据 |
| 返回 | 200；403 无仓库权限 |

### GET /api/dashboard/efficiency — 能效看板

> scope：user_only。权限：`require_org_member` + `check_repo_access`（传 `repo` 时校验当前用户可访问该仓库）。

| Query | `repo`（可选，`gitcode:owner/name` 或 `owner/name`）、`limit`（可选，默认 50，上限 200） |
| 出参 | 按任务聚合的 token/cost 效率：`kpi` 汇总、`contributors` 协作者明细（bot 账号已排除）、`models` 模型分布 |
| 返回 | 200；401 未登录；403 无仓库权限 |

---

## Pipeline 流水线

### GET /api/pipeline/{owner}/{repo} — 仓库流水线路线图

> scope：user_only。权限：`check_repo_access`。

| Path | `{owner}` `{repo}` |
| 出参 | 该仓库 pipeline 路线图（阶段/节点/事件） |
| 返回 | 200；403 无仓库权限 |

> 与 `GET /api/issues/{owner}/{repo}/{number}/pipeline`（Issue 维度，dual）的差异：本接口为**仓库全局**流水线视图。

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

| 出参 | 创建结果（仓库 full_name / scene 应用结果） |
| 返回 | 200/201；400 未配平台 token；404 模板不存在 |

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