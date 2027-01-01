# Issues 对外接口（/api/issues）

> 对外公开，认证：`get_current_user_or_api_key`（JWT 会话 / 会话 token（`tk_`）/ API Key 任一）。
> scope（x-token-scope）：仓库列表/详情/事件/pipeline/`GET status`（读）= **dual**；
> `mine`（个人维度）、`create`（创建人=调用者）与全部**操作/写类**（start/`PUT status`/confirm-done/cancel/resume/pipeline/clarify/attachments 写）
> = **user_only**（`tk_` → 403）——避免 Agent 任意改写需求状态干扰 pipeline。
> 以 **Issue 为中心**聚合：pipeline 阶段（`stage`）+ 需求中心状态（`status`）+ 事件流（`events`）+ 路线图（`pipeline`）。
> 设计：`docs/weekly-03/issues-api-design.md`。
> **CLI 映射**：CLI 命令由 **`operation_id`** 派生——`{根组 issues}_{动词}` → `grape issues <动词>`；
> 查命令：`grape issues -h` / `grape issues <动词> -h`。参数与 API path/query/body 对应（`--owner/--repo/--number/--issue_id/--json/--file/--json-out`）。
> `--json` = JSON 请求体（或 `@file.json`）。

## 概念速览

> 参考：`docs/weekly-03/issues-api-design.md` §一（含两个同名 Task 的澄清）。

| 概念 | 本质 | 载体 | 判别关键 |
|------|------|------|----------|
| **Issue（需求）** | **grape 的需求单元（`#N`）**，pipeline 的**主对象**；需求中心每条记录即一个 Issue，映射到 GitCode/GitHub 等平台的 issue | `issue` 表（`issue_number` 关联平台） | **`stage`**（pipeline 视角）+ **`status`**（需求中心视角） |
| **Event** | 一次触发动作（webhook/A2A），pipeline 的**执行单元** | `events` 表（`seq` 唯一） | **`seq`** |
| **Task（执行实例）** | 一次 **Agent 引擎执行**，Event 的具体落地 | `agent_tasks` 表（`event_seq` 关联） | **`task_id`**（`t_` 前缀） |

> - **Issue 双状态**：`stage`（机器驱动，vod/issue/coding/qa/sre/pending_review/done）由 pipeline 推进；
>   `status`（用户可读，active/processing/awaiting_input/pending_review/completed/cancelled）由 `stage` 映射同步，
>   但 `awaiting_input / completed / cancelled` 可由用户操作直接设置（更高优先级）。两者同存 `issue` 表。
> - **task complete ≠ Issue 完结**：`POST /api/tasks/complete` 完成的是某次引擎执行（对应 Event 的 `event_seq`），
>   不代表需求完结。**Issue #656 起需求完结默认自动化**：流水线**末节点完成且无阻断**（全部节点最新事件
>   completed、无 failed）时服务端自动结单——`stage=done`、`status=completed`、`completed_at` 落库，并联动
>   关闭 VCS Issue（bot token，降级不阻断）；存在 failed 阻断时回退 `pending_review`。人工确认
>   （`confirm-done` / `status` 操作）仅用于显式待确认场景（见下方 confirm-done 说明）。
> - 接口中的 `task_status` 字段即 `issue.status`（需求中心状态）。

---

## GET /api/issues/mine — 我的需求列表（需求中心·个人维度）

> CLI：`grape issues mine`（operation_id=`issues_mine`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_` API Key / JWT；`tk_` → 403） |
| Query | `status`（active/processing/awaiting_input/pending_review/completed）、`repo_key`（可选，按仓库过滤）、`sort_order`（可选，desc/asc）、`mode`（可选，default=状态优先/time=纯时间序）、`created_by_me`（可选）、`assignees`（可选，逗号分隔创建人） |
| 出参 | `{issues: Issue[], sort_order, mode}`（跨仓库，user_id=当前用户） |
| 返回 | 200；401 未认证；403 session token |

> 富化字段：`scene_id/scene_name/stage/is_running/agent_statuses`。若响应含 `statuses`/`node_status` 数值码：0=pending 1=running 2=completed 3=failed 4=cancelled 5=skipped（详见 `GET /api/issues/{issue_id}/pipeline` 说明）。
> 个人维度查询依赖调用者身份（`user_id` 过滤）——session token（`tk_`）无个人语义，故禁。

---

## GET /api/issues/{owner}/{repo} — 仓库 Issue 列表（含阶段/状态/富化聚合）

> CLI：`grape issues list`（operation_id=`issues_list`，仓库参数由 CLI `--owner/--repo` 传入）。

> 归一：仓库「全部」视图的**唯一入口**（收编原 `/api/issues/repo/{owner}/{repo}`，见 `issues-list-merge-design.md`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{owner}` / `{repo}` 仓库 |
| Query | `status`（active/processing/awaiting_input/pending_review/completed/cancelled）、`sort_order`（desc/asc）、`mode`（default=状态优先/time=纯时间序）、`assignees`（逗号分隔创建人）、`include_deleted`（可选，默认 false；`1`/`true` 时返回 VCS 侧已删除的台账卡片供审计，见 Issue #995）、`include_synthetic`（可选，默认 false/0；默认过滤合成订阅卡 `is_synthetic=true`（`issue_number` 为 0/空），传 `1`/`true` 返回并标记 `is_synthetic`/`synthetic_kind`，见 Issue #6550）、`fields`（可选，默认 `full`；`basic` 为查重轻量投影，仅返回 `number`/`title`/`state`/`status`，见 Issue #7789） |
| 出参 | `{issues: Issue[], total: int}`（不限 user_id；默认不含 VCS 侧已删除卡片） |
| 返回 | 200；401 未认证 |

> 仓库列表为公开只读聚合（对齐原 `issues_list` 行为，无仓库权限门禁）。
>
> **Issue #7793：搜索索引与服务端超时**——`q`（标题/编号关键字）长度 ≥3 时走全文索引
> （SQLite FTS5 trigram / MySQL ngram FULLTEXT，MySQL 要求 ngram parser），短关键词、
> 非字母数字关键词及 MySQL 下索引不适用时回退 LIKE；单次搜索受
> `SEARCH_TIMEOUT_SECONDS`（默认 5s）与 `SEARCH_MAX_RESULTS`（默认 100）约束，
> 超时返回 HTTP 504 `{code: "search_timeout", message, timeout_seconds}`。
>
> **Issue #4162：`events_count` 读失败可区分**——事件聚合读失败时卡片
> `events_count` 仍为 0，但同时带 `events_read_error: true`；调用方据此区分
> 「确实没有事件」与「本次读不到事件」（同一标识也出现在 `issues detail`、
> `issues pipeline`、`tasks/current` 出口，口径一致）。
>
> **Issue #995：VCS 存在性过滤**——服务端按 provider（`gitcode:`/`github:` 分别对齐）批量拉取 VCS issue 编号
> （进程内 TTL 缓存 300s）并回写 `issue.vcs_exists`，默认隐藏 `vcs_exists=0`（VCS 侧 404）的卡片；
> 分页模式 `total`/`has_more` 与过滤后集合一致。VCS 校验失败时 fail-open：卡片照常返回并标
> `vcs_check=unavailable`。传 `include_deleted=1` 可返回被隐藏卡片并标 `is_vcs_deleted=true`。
> **Issue #6550：合成订阅卡过滤**——默认排除 `is_synthetic=true` 的合成卡（如 `issue_number` 为 0/空的 assignee 订阅卡；`pr_*` 载体行本就不在列表）；过滤进同一 WHERE，分页 `total`/`has_more` 与过滤后集合同口径。传 `include_synthetic=1` 返回并标记 `is_synthetic`/`synthetic_kind`。PR 订阅伪卡片（`is_pr_event`）不受影响。

> **Issue #7789：分页聚合收窄与查重轻量模式**——分页请求只按当前页 issue 编号批量查询事件/stage/附件，PR 订阅伪卡片先以轻量投影参与合并排序、切页后只回填页内 PR 重字段；`fields=basic` 跳过事件/阶段/附件富化与 PR 字段回填，仅返回查重所需 `number`/`title`/`state`/`status`。大仓库可用 `q`/`statuses` 收窄、调整 `per_page` 或使用 `fields=basic` 控制单次耗时。

Issue 对象字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `number` | int/string | 可用标识（恒非 null）：真实卡为 VCS Issue 编号（等同 `issue_number`）；合成卡为稳定引用 `synthetic:<kind>:<card_id>` |

> **契约版本 2.3.1rc1（Issue #6514 A14，2026-12-11）**：`number` 字段类型由 `int` 拓宽为 `int|string`（合成卡透出 `synthetic:<kind>:<card_id>` 而非 null）。属既有对外响应字段类型/语义变更，已按契约版本策略递进 2.3.1b1 → 2.3.1rc1 并在 `x-changelog.breaking` 登记。调用方迁移：严格按 int 断言的消费者需容忍 string（`synthetic:` 前缀与真实编号不相交）；真实卡路径行为不变。

| `state` | string | 卡片生命周期态：真实卡 `open`/`closed`，合成卡 `synthetic` |
| `incomplete` | bool | 编号不可用于真实查重/关联（合成卡或非原生 ident）时为 true，供 CLI 输出告警 |
| `id` | int | **台账卡片 id**（`issue.id`，即 `/api/issues/{issue_id}/...` 操作入参），**不是** VCS 编号 |
| `issue_number` | int | **VCS 侧 Issue 编号**（GitCode/GitHub），与 `grape git-repo issues get --number` 同口径；与 `id` 不可互用 |
| `vcs_exists` | bool | VCS 侧是否仍存在该编号（`false`=已删除） |
| `is_vcs_deleted` | bool | `= !vcs_exists`，便于前端/Agent 直接判定 |
| `vcs_check` | string | 卡片级校验结果：`ok`=已确认存在/已确认删除；`unavailable`=该校验失败或单卡复核 unknown（fail-open，卡片未隐藏） |
| `title` | string | 标题 |
| `status` | string | 需求中心状态（active/processing/awaiting_input/pending_review/completed/cancelled） |
| `stage` | string | pipeline 阶段（vod/issue/coding/qa/sre/pending_review/done） |
| `assignee` | string | 责任人（GitCode 用户名） |
| `scene_id` / `scene_name` / `scene_source` | string | 开发场景（vod / repo_default） |
| `is_running` | bool | 是否有运行中的 agent |
| `agent_statuses` | array | 各 agent 状态摘要 |
| `is_subtask_mode` | int | 0/1 多任务模式 |
| `parent_issue_id` / `parent_issue_number` | string/int | 父任务 |
| `events_count` | int | 该 Issue 事件数 |
| `latest_event` | object? | 最新事件（seq 升序末条） |
| `is_synthetic` | bool | 是否为合成订阅卡（默认列表已过滤；`include_synthetic=1` 时可见） |
| `synthetic_kind` | string | 合成类型：`assignee_subscription`=0 号 assignee 订阅卡 / `pr_subscription`=PR 订阅伪 id 载体卡 / 空串=真实 Issue（见 Issue #6550） |

> 空仓库返回 `{"issues": [], "total": 0}`。

---

## POST /api/issues/{owner}/{repo} — 创建 Issue（对外统一创建入口）

> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）。
> CLI：`grape issues create`（operation_id=`issues_create`；**并非 `/api/issues/create`**，见 README「CLI 命令映射」）。
> 创建 GitCode Issue + 建档 + 触发 pipeline（创建人 = 调用者本人，故 session token 不适用）。

请求头：`Content-Type: application/json`

请求体：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `title` | string | ✅ | 任务/Issue 标题 |
| `description` | string | 否 | 任务描述（将成为 Issue body） |
| `repo_key` | string | 否 | 仓库（缺省按 `{owner}/{repo}` 拼） |
| `assignee` | string | 否 | 责任人 GitCode 用户名，默认当前用户 |
| `priority` | int | 否 | 企业空间优先级 ID（正整数）。仅原生声明映射的平台（GitCode 企业空间）支持并转发为 `issue_severity`；其它平台显式传值返回 422，不再静默落默认值。省略=平台默认 |
| `issue_type` | string | 否 | 企业空间 Issue 类型名（非空字符串，需与空间高级 Issue 设置一致）。仅 GitCode 企业空间支持；其它平台显式传值返回 422。省略=平台默认 |
| `scene_id` | string | 否 | 关联场景 ID |
| `is_subtask_mode` | int | 否 | 0/1 多任务模式 |
| `pr_intervention` | object | 否 | Issue #6789 介入建单上下文：`pr_number`/`event_seq`/`round`/`failed_version`/`current_version`/`action`/`target`/`acceptance`，缺失轮次/版本返回 400；同 (PR, 失败事件) 已有介入单时复用不重复建单 |

出参：

```json
{
  "ok": true,
  "issue_id": 101,
  "task_id": 101,
  "issue_number": 5,
  "created": true,
  "assignee": "Jason7602",
  "is_subtask_mode": 0,
  "message": "任务已创建（Issue 已同步）"
}
```

> `issue_id`（= `task_id` 兼容别名）为**需求卡片 id（issue.id）**，非执行实例 id。返回：200 成功；400 仓库/标题/描述缺失或编码完整性校验失败（见下）；409 同标题 Issue 已存在；422 建单后 priority/issue_type/正文回读未落地（附已建 Issue 号；回读通道不可用仅告警并保留成功结果）；502 建 GitCode Issue 失败。
> **编码完整性校验（Issue #7537）**：`title`/`description` 中去空白后长度 ≥8、`?` 占比 ≥0.5、最长连续 `?` ≥4 且不含 CJK 字符（`[\u4e00-\u9fff]`）时，视为非 ASCII 内容被静默替换为 `?` 的疑似编码丢失 payload，入口返回 **400** `{"detail":{"code":"issue_text_encoding_lost","message":"...","hint":"..."}}`（含 `reason` 同码与修复提示），**不建单、不写事件、不触发流水线**。请将请求体写入 UTF-8 文件后用 `grape issues create --json-file <path>` 提交，或在 Windows 控制台先切换 UTF-8 输出编码（`chcp 65001` / `PYTHONIOENCODING=utf-8`）再重试；正常中文、英文偶发 `?` 与 URL query 不受影响。

---

## GET /api/issues/{owner}/{repo}/{number} — 单个 Issue 详情

> CLI：grape issues detail --owner {owner} --repo {repo} --number {number} --json-out（operation_id=issues_detail）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{owner}` / `{repo}` / `{number}` 仓库 + Issue 编号 |

| 出参 | `{...Issue 字段, state, labels, events: Event[], pipeline: Pipeline, synced_by_fallback?, events_read_error?, data_scope?, duplicate_card_count?, duplicate_card_ids?}` |
| 返回 | 200 成功；403 仓库未托管/未关联（`error_code=REPO_NOT_MANAGED`，见下）；404 Issue 不存在（含语义区分，见下）；401 未认证 |

> **未托管仓库前置校验（Issue #5413）**：解析出仓库后、读取平台台账聚合与 VCS 兜底之前，
> 先校验仓库是否已在平台托管/关联。未托管/未关联 → **403**，错误体含
> `error_code=REPO_NOT_MANAGED`（`reason=repo_not_managed`），`message` 明确「仓库未托管/未关联」，
> `suggestion` 提示先托管/关联仓库，或改用 `grape git-repo issues get` 直连读取。
> 已托管仓库不受影响：台账确无该 Issue 时仍按下方「404 语义区分」返回
> `issue_not_found`（含 `Retry-After` 头）。`grape git-repo issues *` 直连链路行为不变。

> **`body` / `task_description`（Issue #7048）**：`Issue` 字段新增 `body` 与 `task_description`，
> 均取台账 `issue.task_description`（关闭单同样返回，不再因缺带 title 的事件而退化为空正文）。
> VCS 兜底补建分支取远端 Issue 的 `body`/`description`；`issue_state` 过渡期兜底表无这两列，
> 命中该兜底行时 `body=""`。

> **events_count 一致性（Issue #4162）**：`events_count` = 本地 events 条目数，与
> `issues events`（total）同口径同源；VCS 兜底分支不再硬编码 `events_count=0/events=[]`——
> 本地存在该 number 的事件时收窄重查回填真实条数与事件（无事件才为 0）。DB 聚合读失败
> 经收窄重查仍失败时，响应携带 `events_read_error: true` 可区分标识（不伪装成「0 条」假阴性）。
> **seq 来源 / 读数时点（Issue #4162 / #5378）**：`events[]` 条目带 `seq_source: "live"`（本部署
> events 表全局单调序号，与 `events list/detail` 同一序列，可按 seq 精确互查）。顶层另带
> `seq_source`（stage/owner_agent/events 的 live 读数域）、`seq_sources`（pipeline 参与域）、
> `as_of`（读数时点）与 `latest_seq`（live 域最新事件序号）。`pipeline.segments[]` 保留各自
> `seq_source: "live"`（events 表重构）或 `"archive"`（event.json 档案，另属一个序列域，不得与
> 本地 seq 混淆）；live 与 archive 并存时默认跨域合并（`pipeline.seq_source=merged`），不再
> archive 短路。可用 query `seq_domain=auto|live|archive|merged` 显式选择读数域；读数域未包含
> 最新 live 事件时 `seq_domain_mismatch=true`，原因见 `seq_domain_mismatch_reasons`。

> **轻量视图（Issue #7840）**：可选 query `summary=true`（默认 false）投影 events 与 pipeline segments——events 保留 `seq`/`event_type`/`status`/`conclusion`/`failure_info.error_code`，省略与结论重复的 `result` 正文；segments 仅保留摘要与 `task_ref`/`result_ref` 等引用，并裁剪 progress 长串。可选 `fields` 为逗号分隔的 `events.<field>`/`segments.<field>` 白名单（如 `fields=events.seq,events.status,segments.output.conclusion`），非法字段返回 400 `INVALID_FIELDS`。不传新参数时响应与原有行为完全一致。

> **404 语义区分与兜底解析（Issue #667）**：内部三表（issue/issue_state/events）未命中时，服务端按
> `owner/repo + number` 调 VCS API 核实 Issue 存在性：存在 → 自动补建内部需求卡行并正常返回
> （出参带 `synced_by_fallback: true`）；404 detail 含 `reason` 字段——
> `reason=issue_not_found`（VCS 侧亦无此 Issue，可能已删除，属预期 404）与
> `reason=internal_sync_missing`（VCS 无法核实且内部缺行，`suggestion` 提示稍后重试/检查 webhook 同步链路）。
> **无需求卡片语义（Issue #7460）**：Issue 存在但平台无需求卡片行（VCS 侧存在的纯 VCS
> Issue，或仅有事件无 `issue` 卡片行）时仍返回 200（VCS 投影/事件仍可读），并带顶层
> `code: "not_requirement_card"` 与 `requirement_card: {exists: false, issue_number,
> source: "vcs"|"ledger"}`，与 404 `issue_not_found`（不存在）、404 `internal_sync_missing`
> （存在性无法核实/查询失败）三态可编程区分。
>
> Agent 侧降级指引：命中 `issue_not_found` 不再重试；命中 `internal_sync_missing` 可短暂重试一次，
> 持续失败再走人工排查。

> **`issue_id` 字段与两套 id 体系（Issue #569）**：出参含 `issue_id`（issue 表主键，**平台内部需求卡片 id**），
> 可直接作 `awaiting-input` / `pending-review` / `review-pass` 等的 `--issue_id`（首选服务端注入的
> `$GRAPE_ISSUE_ID`，与本字段同源）；`number` 是 **GitCode 侧 Issue 编号**，与内部卡片 id 不同；
> `grape git-repo issues get` 返回的 `id` 是 **GitCode 侧 id**，与平台内部 id **不可混用**——
> 严禁把 `number` 或 GitCode 侧 `id` 传入 `--issue_id`（否则 404/403）。无 issue 卡片行（过渡期兜底）时
> `issue_id` 为 null，此时用 `$GRAPE_ISSUE_ID`。

> **`skipped_events`（Issue #7466 / #8000）**：Issue 详情透出 `event_skipped` 记录
> （reason 含 `user_confirm_done`、`user_cancel`、`user_resume`、`outbound_ledger_hit`、
> `system_auto_comment`、`duplicate_comment_delivery` 等），每项为
> `{reason, event_type, detail, comment_id, created_at}`；`comment_id` 从 detail 解析，
> 可按评论 ID 定位被跳过的评论及原因；无记录时为 `[]`。

> **顶层 `state` / `labels`（Issue #4092）**：出参与 `git-repo issues get` 同数据源、同口径原值
> （不做二次归一）——单次 `issues detail` 即可复核 Issue 状态与标签，不必再补 1-2 次
> `git-repo issues get`。VCS 通道不可用/无可用 token 时降级为 `state=""`、`labels=[]`
> （字段恒在场，详情主链路不失败）；本地未命中转 VCS 兜底出口同样带 `labels`。

`events` 结构（seq 升序）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `seq` | int | 事件唯一序号 |
| `event_type` | string | issue_opened / issue_comment / pull_request_updated / ... |
| `agent_type` | string | vod / issue / coding / qa / sre |
| `title` | string | 事件标题（缺省取 event_type） |
| `actor` | string | 触发人 |
| `summary` | string | 摘要 |
| `status` | string | completed / running / failed / skipped |
| `created_at` | string | 事件时间（已格式化） |

`pipeline` 结构：

| 字段 | 类型 | 说明 |
|------|------|------|
| `issue` | object | 关联 Issue（number） |
| `summary` | string | pipeline 汇总 |
| `status` | string | 终态 |
| `segments` | Segment[] | 分段链（seq/agent/event_type/status/runtime/skill/output）；每段带 `seq_source`（live/archive）、`status_source`（`events.status` / `archive`）与段级 `as_of`（与顶层同源）；同 seq 以 live（events 表）为权威，状态口径与 `events list` 终态一致（Issue #6027 / #7616） |
| `seq_source` | string | 读数域：`live` / `archive` / `merged`（Issue #5378） |
| `seq_sources` | string[] | 参与读数的域（如 `["archive","live"]`，Issue #5378） |
| `as_of` | string | 本次读数时点（UTC ISO，Issue #5378） |
| `latest_seq` | int\|null | 所读域最新序号（merged 取 live 最新，Issue #5378） |
| `live_latest_seq` / `archive_latest_seq` | int\|null | 两域各自最新序号，供跨域对账（Issue #5378） |
| `seq_domain_mismatch` | bool | 读数域未包含最新 live 事件（如 archive-only 而 live 有新事件，Issue #5378） |
| `seq_domain_mismatch_reasons` | string[] | 显式原因枚举（Issue #5378） |

> Issue #5378：live 与 archive 并存时默认跨域合并（`seq_source=merged`，各段保留 `seq_source`），
> 不再 archive 短路覆盖 live；无 live 事件时降级 archive，无档案时由 `events` 表重构。
> Issue #6027：跨域合并时同一 seq **以 live（events 表）为权威**（archive 快照的 `running`
> 不会覆盖 live 已落库的 `completed`/`failed`），`segments[].status` 与 `events list` 终态一致。
> Issue #7616：`segments[].status` 由对应 seq 的非空 `events.status` 唯一权威派生，事件进入终态后
> 下一次请求即刷新；`status_source` 区分权威来源（live 段 `events.status`，无 live 对应或 live
> status 为空的归档历史段 `archive`），段级 `as_of` 与顶层 `as_of` 同源。状态权威独立于所选
> 读数域：即使显式 `seq_domain=archive`，同 seq 归档段的 status 仍取非空 `events.status`
> （`seq_source` 保留 `archive`，`status_source` 标 `events.status`），空 live status 不覆盖归档状态。

---

## GET /api/issues/{owner}/{repo}/{number}/events — 该 Issue 的事件列表

> CLI：grape issues events --owner {owner} --repo {repo} --number {number} --json-out（operation_id=issues_events）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（`grape_`/JWT/`tk_`）；`tk_` 限定其绑定仓库（跨仓库 → 403） |
| Path | `{owner}` / `{repo}` / `{number}`（`5` 或 `#5` 均可，`#` 需 URL 编码 `%23`） |
| 出参 | 非空：`{events: Event[], segments: Event[], total: int}`；空事件流：`{events: [], segments: [], total: 0, events_count: 0, source: "ledger"\|"vcs"}`；无平台需求卡片时（空/非空均适用）另带 `code: "not_requirement_card"` 与 `requirement_card`；读失败：`{events: [], segments: [], total: 0, read_error: true}` |
| segments[].output | `{actions, conclusion, artifacts, next_step, issue_summary}`（来自 events.structured_output，无则省略） |
| segments[].logs | 执行消息列表（来自 events.agent_logs） |
| 返回 | 200（含空事件流）；403（tk_ 跨仓库）；404 Issue 不存在（`detail.error_code` 区分 `issue_not_found` / `internal_sync_missing`）；401 未认证 |

> **total 一致性与 seq_source（Issue #4162）**：`total` 与 `issues detail.events_count` 同口径
> 同源（本地 events 条目数，seq 升序）；`events[]`/`segments[]` 条目带 `seq_source: "live"`
> ——seq 为本部署 events 表全局单调序号，与 `events list --seq` / `events detail` 精确互查
> 同一事件。DB 聚合读失败经收窄重查仍失败时，响应携带 `read_error: true`（区分读失败与真 0 条）。

> **空事件流、无需求卡片与不存在（Issue #6168 / #7460）**：Issue 存在但无事件时返回 200 空事件流
> （`total=0`、`events_count=0`、`source=ledger|vcs`），调用方据此区分「无事件流」与
> 「不存在」。events 响应无论空事件流或非空事件，只要平台无 `issue` 需求卡片行均另带
> `code: "not_requirement_card"` 与 `requirement_card: {exists: false, issue_number,
> source: "vcs"|"ledger"}`（与 `issues detail` 同口径；`source=vcs` 表示仅 VCS 侧存在，
> `source=ledger` 表示仅有事件/兜底状态行无 `issue` 卡片行）。仅 VCS 侧明确无此 Issue 时
> 返回 404 `error_code=issue_not_found`（带 `Retry-After` 退避头）；存在性无法核实（查询失败）
> 时返回 404 `error_code=internal_sync_missing`，与 `issues detail` 同口径。

> 仅返回该 Issue 的事件，seq 升序；只读聚合，不影响 issue_state/events。该接口是事件数据在
> Issues 主题下的按 Issue 聚合视图（operation_id=`issues_events`，CLI 根组为 `issues`）。

---

## GET /api/issues/{owner}/{repo}/{number}/pipeline — Issue pipeline 路线图

> CLI：grape issues pipeline --owner {owner} --repo {repo} --number {number} --json-out（operation_id=issues_pipeline）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{owner}` / `{repo}` / `{number}` |
| 出参 | `{issue: object, summary: string, status: string, segments: Segment[], events_read_error?}` + Issue #539 可选业务状态字段（见下） |
| 返回 | 200 成功；404 Issue 不存在；401 未认证 |

> **Issue #4162：读失败不伪装 404**——事件聚合读失败（收窄重查仍失败）时返回
> 200 + `events_read_error: true`（`segments` 可能为空，语义是「读不到」而非
> 「Issue 不存在」）；archive 档案段的 `seq_source=archive` 仍照常下发。

> **Issue #5378：读数域 + 读数时点**——顶层新增 `seq_source`（`live`/`archive`/`merged`）、
> `seq_sources`、`as_of`、`latest_seq`、`live_latest_seq`/`archive_latest_seq`；`segments[]`
> 各自保留 `seq_source`。live 与 archive 并存时默认跨域合并，不再 archive 短路覆盖 live；
> 可用 query `seq_domain=auto|live|archive|merged` 显式选择。读数域未包含最新 live 事件时
> `seq_domain_mismatch=true`，原因见 `seq_domain_mismatch_reasons`（与 #4902 completion
> `mismatch` 分字段，语义不混用）。

> **轻量视图（Issue #7840）**：可选 query `summary=true`（默认 false）将 segments 投影为摘要与 `task_ref`/`result_ref` 等引用，省略大段正文并裁剪 progress 长串；可选 `fields` 为 `events.<field>`/`segments.<field>` 逗号分隔白名单，非法字段返回 400 `INVALID_FIELDS`。

`segments[].output`：

| 字段 | 类型 | 说明 |
|------|------|------|
| `conclusion` | string | 结论 |
| `next_step` | string | 下一步 |
| `actions` | string[] | 动作清单 |
| `artifacts` | string[] | 产出/标识 |
| `issue_summary` | string | 一句话摘要 |
| `task_ref` | object | Issue #539 可选：阶段关联 runtime 任务引用 `{task_id, task_status, query_path}`；无关联任务 → `{task_id: null, task_status: "unavailable", query_path: ""}` |
| `result_ref` | object | Issue #539 可选：阶段结果引用 `{status}`，`status` 枚举：`available`（附脱敏 `summary`）/ `pending`（任务在途）/ `unavailable`（无结果或不可读）。`query_path` 指向 `GET /api/runtime/tasks/{task_id}/status`（授权后可查全量） |

**Issue #539 语义澄清与新增顶层字段**：顶层 `status` 仅表示**事件执行结束**（如 `completed` = 最后一个事件执行完毕），不代表需求已确认或生产发布完成。需求级业务状态由以下可选字段独立暴露：

| 字段 | 类型 | 说明 |
|------|------|------|
| `issue_stage` | string | 需求当前阶段（issue.stage，issue_state 兜底） |
| `issue_task_status` | string | 需求中心状态（issue.status） |
| `review_status` | string | 需求级业务状态枚举：`pending_review`（待人工确认）/ `completed`（含生产发布完成）/ `cancelled` / `awaiting_input` / `in_progress`（流水线执行中，生产尚未开始）/ `unknown`（无法判定，显式标注） |

> 典型场景：SRE（末节点）执行完成后需求进入 `pending_review` 待人工确认，此时顶层 `status=completed` 仅表示事件执行结束，`review_status=pending_review` 才表示需求仍等待人审/发布（真实样本 #428）。旧字段语义与结构不变，新增字段均为可选，旧客户端无破坏；摘要仅含脱敏 conclusion，不透出受限日志与凭据。

> Issue #5378：live（events 表）与 archive（event.json 档案）并存时默认跨域合并
> （`seq_source=merged`，各段保留 `seq_source`），不再 archive 短路；可用 `seq_domain` 显式
> 选择单域。无 live 事件时降级 archive，无档案时由 `events` 重构。

---

## Issue 操作（按 `{issue_id}` 定位）

> CLI：`grape issues <动词>`（`grape issues start / status / confirm-done / cancel / resume / clarify ...`，
> 由 operation_id 派生，见 README「CLI 命令映射」）。
> `{issue_id}` = `issue.id`（需求中心列表返回的 `id` 字段）。
> scope：`status 读（GET）` = **dual**；`start` / `status 写（PUT）` / `attachments 读` = **user_only**；
> `confirm-done` / `cancel` / `resume` / `pipeline` / `clarifications` / `clarify` / `attachments 写` = **user_only**（`tk_` → 403）。
> ⚠️ 操作/写类端点一律 **user_only**：`issue.status` 是需求中心用户可读状态（awaiting_input/completed/cancelled
> 可用户直接设置，高优先级），放行 Agent（`tk_`）任意改动会与 pipeline 驱动的 `stage` 脱钩、干扰任务执行。
> 通用错误：404 需求不存在 / 403 无权 / 401 未认证。

### POST /api/issues/{issue_id}/start — 打开会话

> CLI：grape issues start --issue_id {issue_id} --json-out（operation_id=issues_start）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | `{"status": "active"}`（仅校验归属并返回当前状态，不翻转状态） |
| 返回 | 200；403 非本人需求；404 需求不存在；401 |

> 「去对话」入口：跳转 Chat 前调用，确认可访问并取当前状态。纯前端导航预检，Agent 执行期无此场景，故不对外放开 `tk_`。

### GET /api/issues/{issue_id}/status — 查询状态（轮询）

> **GET 轮询（issues_status_get）无独立 CLI 子命令**：grape issues status 仅暴露 PUT 迁移（issues_status）——轮询用 grape issues detail/grape issues events 的 status 段或前端。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{issue_id}` string（数字内部 id 或 `#pr_<pr_num>_<scene_id>` 伪 id） |
| 出参 | `{"id", "status", "repo_key", "issue_number", "title", "completed_reason", "completed_at", "review_point", "review_status", "source", "fallback_reason", "task_status", "task_issue_id", "status_source", "status_updated_at", "status_conflict", "as_of", "inflight_event", "last_failed_event", "current_event", "current_event_seq"}` |
| 返回 | 200；404 需求不存在；401 |

> **缺台账回退（Issue #7048 AC-4）**：`issue` 无该卡片行时，PR 订阅伪 id 先按
> `agent_tasks.issue_id=#pr_<pr_num>_<scene>` 精确命中请求 scene 的任务态；该键无任务行
> 才按 PR 号前缀回退到该 PR 的任一 scene，前缀为字面锚定的 `#pr|<pr_num>|_*`（ESCAPE '|'，
> `_` 不作通配，避免 `#pr_12_*` 命中 `#pr_123_*`）。响应 200 且
> `source="fallback"`、`fallback_reason="issue_ledger_missing"`；`task_status`/
> `task_issue_id`（实际命中的任务键，用于识别是否回退到其它 scene）/`status_source`/
> `status_updated_at`/`status_conflict` 为任务行的读时投影（口径同 `events detail`）。
> 回退分支无台账行，`title`/`stage` 为空串。
> 数字入参是内部卡片主键，缺台账行时无法映射 Issue 编号，仍 404（不把主键当编号，避免返回同号其它 Issue）；
> 无任务态可回退亦 404。正常台账命中时 `source=""`、`task_status=null`、`task_issue_id=""`。
> **在途优先（Issue #7718）**：存在未终结的在途派发事件（pending/queued/dispatched/running）时，`status` 反映该事件状态（`completed`/`cancelled` 保持既有终态）；同时返回 `inflight_event`（含 seq/状态/agent/时间戳）、`last_failed_event`（最近 failed/timeout_failed 事件的 seq/状态/时间戳）、`current_event`/`current_event_seq` 与读数时点 `as_of`。无在途派发时既有状态读数不变。

> 供轮询至终态（completed/cancelled）：调用 `grape issues status --issue_id {issue_id}`（GET 无 body 分支）或 `grape issues detail` 查看。

### PUT /api/issues/{issue_id}/status — 状态迁移

> CLI：grape issues status --issue_id {issue_id} --json '{"status":"processing"}' --json-out（operation_id=issues_status）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| Body | `{"status": "processing"}`（active/processing/awaiting_input/pending_review/completed/cancelled 按流转规则） |
| 出参 | `{"ok": true, "issue_id": ..., "status": "processing"}` |
| 返回 | 200；400 非法迁移；403 无权；404 需求不存在 |

> 流转：active→processing→awaiting_input→pending_review→completed/cancelled；终态不可改。
> **写状态仅限用户本人（JWT / `grape_`）**：`status` 是可被用户高优先级覆盖的「需求中心状态」，若允许 `tk_`
> 会话 token（Agent 执行期）修改，可能与 pipeline 推进的 `stage` 冲突，造成状态不一致、干扰任务执行。

### POST /api/issues/{issue_id}/confirm-done — 确认完成

> CLI：grape issues confirm done --issue_id {issue_id} [--json '{"confirmation":"user_confirmed"}'] --json-out（operation_id=issues_confirm_done）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| Body | `{"confirmation": "user_confirmed"}`（可选） |
| 出参 | `{"ok": true, "issue_id": ..., "status": "completed", "stage": "done"}`；终态幂等 `already_done: true` |
| 返回 | 200；400 已取消；403；404 |

> 任意阶段可确认完成（stage→done）；开发者确认需求完结。

> **Issue #656 人工确认触发条件**：末节点完成且无阻断的 Issue 已由流水线**自动结单**（无需本接口）。
> `confirm done` 仅用于以下显式需人工确认场景：
> 1. issue 处于 `pending_review`（Agent 显式审核点 / 末节点 failed 阻断回退 / Issue 关闭待审核）；
> 2. 用户侧提前收口仍处 active/processing/awaiting_input 的 Issue（如 PR 已合入、卡流转）。
> 幂等：已 completed 再次调用返回 `already_done`，不重复关闭 VCS Issue。

### POST /api/issues/{issue_id}/cancel — 取消

> CLI：grape issues cancel --issue_id {issue_id} --json-out（operation_id=issues_cancel）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | `{"ok": true, "issue_id": ..., "status": "cancelled", "agents_cancelled": n}`；终态幂等 `already_cancelled: true` |
| 返回 | 200；400 已完成不可取消；403 存在但非本人（`无权操作该需求：仅需求本人可取消`）；404 需求不存在 |

> 取消即终止运行中 agent + 停流水线。
> **Issue #5211 口径**：先按全局主键判存（不存在才 404），再判归属（非本人 403），与 `PUT /api/issues/{issue_id}/status` 一致——404 只表示记录不存在，不再把「无权限」掩盖成「不存在」。

### POST /api/issues/{issue_id}/resume — 恢复

> CLI：grape issues resume --issue_id {issue_id} --json-out（operation_id=issues_resume）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | 可恢复状态：`{"ok": true, "issue_id": ..., "status": "processing", "resumed": true}`（回到取消前 stage 继续流转）；已处于 `processing` 时幂等返回 `{"ok": true, "issue_id": ..., "status": "processing", "resumed": false, "dispatch": "skipped"}`，不重复派发 |
| 返回 | 200（可恢复状态 `cancelled`/`failed`/`awaiting_input` 重新进入处理；已处于 `processing` 幂等返回 `resumed=false`）；400 其他状态不可恢复，`detail.message` 携带当前状态；403；404 |

### POST /api/issues/{issue_id}/reactivate — 回迁中转/失败态（Agent）

> CLI：`grape issues reactivate --issue_id {issue_id} --json-out`（operation_id=`issues_reactivate`，Issue #6905）。
> Agent 回迁入口：`awaiting_input` / `pending_review` / `failed → processing`；终态拒绝，重复调用幂等。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅仓库作用域 worker 会话 `tk_`；`tko_`/`grape_`/JWT → 403） |
| Path | `{issue_id}` int（需求卡片 id） |
| 出参 | `{"ok": true, "issue_id": ..., "status": "processing", "changed": true, "reason": ""}`；幂等 `changed=false reason=already_active` |
| 返回 | 200；400 缺少仓库/编号；403 非 worker 会话 token（`tko_`/`grape_`/JWT）/ 仓库作用域不匹配；404 需求不存在；409 ok:false reason=terminal_status（completed/cancelled）/ terminal_delivery_suppressed（PR 已合入且 Issue 已关闭，含 failed 状态，回迁被抑制）/ not_transitionable，detail 回带 current_status、allowed_transitions（由迁移矩阵派生，终态含 reopen/resume 实际落点 `processing`；交付终态抑制时为空）与 reason 对应的 next_action（completed→reopen、cancelled→resume，二者 user_only 需用户/维护者执行；交付终态→无需回迁），无副作用；500 回迁异常（不写状态） |

> 状态迁移复用 `_resume_issue_rows` 单源：`pending_review` 同时把 stage 回落到 owner_agent；
> 真实迁移写一条 `issue_reactivated` 审计事件（from/to/operator）。POST `awaiting-input` 对
> `failed` 返回 409（`awaiting_input`/`pending_review` 为合法来源，返回 200），
> `allowed_transitions=["processing","cancelled","pending_review"]`（迁移矩阵中 failed 的目标态），
> `next_action="grape issues reactivate --issue_id ..."` 指向本端点（会话可执行）。
> `completed`/`cancelled` 终态同样 409：allowed 含矩阵目标与实际落点 `processing`，
> `next_action` 指向 `grape issues reopen`/`grape issues resume`（user_only，需用户/维护者执行）。

### GET /api/issues/{issue_id}/pipeline — 流水线路线图

> CLI：grape issues detail --owner {owner} --repo {repo} --number {number} 更常用；或按 op issues_pipeline_detail（无独立命令，CLI 合并到 detail/pipeline）——查 grape issues -h。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | `{"scene_id", "scene_name", "current_stage", "nodes", "events"}` + Issue #539 可选：`{"issue_stage", "issue_task_status", "review_status", "sre_result"}`（nodes 含 `node_status` 数值码 0-5 + `latest_event`） |
| 返回 | 200；403；404 |

> 节点状态由 `compute_node_statuses` 统一计算（与流水线菜单页一致）；`node_status`：0=pending 1=running 2=completed 3=failed 4=cancelled 5=skipped。
> Issue #539：`review_status` 为需求级业务状态（`pending_review`=待人工确认，节点全 ✓ 仅表示事件执行结束）；`sre_result` = `{task_ref, result_ref}`（SRE 最新任务的引用与脱敏结论摘要，`result_ref.status` 枚举 available/pending/unavailable），供详情页区分「阶段执行完成」与「待人工确认」。

> **轻量视图（Issue #7840）**：可选 query `summary=true`（默认 false）投影 events、nodes 的 `latest_event` 并裁剪 progress 长串（events 保留 `seq`/`event_type`/`status`/`conclusion`/`failure_info.error_code`）；可选 `fields` 为 `events.<field>`/`segments.<field>` 逗号分隔白名单，非法字段返回 400 `INVALID_FIELDS`。

### GET /api/issues/{issue_id}/clarifications — 澄清历史

> CLI：grape issues clarifications --issue_id {issue_id} --json-out（operation_id=issues_clarifications）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | `{"messages": [...], "conversation_id": "...", "issue_url": "..."}` |
| 返回 | 200；403；404 |

### POST /api/issues/{issue_id}/clarify — 回复澄清

> CLI：grape issues clarify --issue_id {issue_id} --json '{"message":"..."}' --json-out（operation_id=issues_clarify）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| Body | `{"message": "..."}` |
| 出参 | `{"ok": true, "message": "澄清已发送到 Issue 并同步到任务会话"}` |
| 返回 | 200；400 message 空；403；404 |

> 同步发 GitCode Issue 评论（`💬 开发者澄清` 前缀）+ 写入任务会话；awaiting_input 自动恢复 processing。

### POST /api/issues/{issue_id}/awaiting-input — Agent 声明需求待澄清（澄清三件套·发起）

> 原 `/api/tasks/awaiting-input` 迁移而来（`issue-explicit-awaiting-input-api-design.md`）：awaiting-input 只修改
> **issue 状态**、与任务生命周期正交（单信号），故归属 issues，与 `clarifications`（历史）、`clarify`（用户回复）同组。
> CLI：`grape issues awaiting-input --issue_id {issue_id} --json '{"questions":["问题1","问题2"]}' --json-out`（也接受 `{"questions":"问题1；问题2"}`；operation_id=`issues_awaiting-input`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅 `tk_`；`grape_`/JWT/`BOT_GITCODE_TOKEN` → 403） |
| Path | `{issue_id}` int（需求卡片 id） |
| Body | `{"questions": <string \| string[]>, "reason": "...", "issue_number": 0?}`（questions 接受字符串或字符串数组，数组按换行拼接、去空项；空/全空白返回 400，非字符串元素返回 422，均附格式示例） |
| 出参 | `{"ok": true, "issue_id": 210, "status": "awaiting_input", "changed": true}` |
| 返回 | 200；400 questions 缺失；403 非会话 token / 仓库作用域不匹配 / agent 不在绑定场景节点；404 需求不存在（含语义区分，见下）；409 ok:false reason=terminal_status（completed/cancelled）/ reason=not_transitionable（pending_review 等），detail 回带 current_status、`required_scope`（session_only/user_only）与 `suggestion`（纯命令名+参数），无副作用；500 内部迁移错误（ok:false reason=error，不改状态） |

> **卡片缺行兜底（Issue #667）**：`{issue_id}` 无对应卡片行时，可在 Body 附 `issue_number`
> （GitCode 侧编号，须落在会话 token 的仓库作用域内）——服务端按该编号复用既有卡行；
> 无卡行则经 VCS 核实存在后自动补建（`ensure_issue_task`）再执行状态迁移。404 detail 的 `reason`：
> `issue_not_found`（VCS 侧无此 Issue）/ `internal_card_missing`（卡片 id 与 issue_number 兜底均未命中，
> `hint` 给出 `grape issues detail` 解析指引）。`GRAPE_ISSUE_ID` 注入侧同步修复：事件链路注入时发现
> 卡片行缺失会先补建再注入，消除「同步时序未到 → 空 id」缺口。

> 鉴权：会话 token 的 `(repo_key, agent_type)` 作用域——须与需求的 repo_key 一致且 `agent_type∈{vod,issue}`
> 或属于需求绑定场景节点（Issue #655 / #7539）。效果：`active/processing/failed → awaiting_input` 原子迁移（`changed` 可观测，Issue #7539 放开 failed 澄清出口）、
> 写入澄清问题到会话（`clarifications` 可直接看到）、向本人飞书 bot 发静态卡片（无配置则跳过）；
> 与 `clarify` 回复闭环（awaiting_input → processing）。不终态化、不钉住任务（C 单信号）。
> 409 的 `suggestion` 为纯命令参数，`required_scope` 标明可调用身份：failed/pending_review 为 session_only（tk_ 可执行），completed/cancelled 为 user_only（reopen/resume 需用户/维护者 token，tk_ 不可执行）。


### POST /api/issues/{issue_id}/recover-failed — Agent 重新激活失败需求

> Issue #7539：会话级恢复入口，把 `failed` 需求重新激活为 `processing`（不自动派发）。
> CLI：`grape issues recover-failed --issue_id {issue_id} --json '{"reason":"..."}' --json-out`（operation_id=`issues_recover_failed`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅 `tk_`；`grape_`/JWT → 403） |
| Path | `{issue_id}` int（需求卡片 id） |
| Body | `{"reason": "..."}`（可选，写入审计事件） |
| 出参 | `{"ok": true, "issue_id": 210, "status": "processing", "changed": true, "reason": ""}`；重复调用 `changed:false` + `reason=already_processing`（或 `already_active`） |
| 返回 | 200；403 非会话 token / 仓库作用域不匹配 / agent 不在绑定场景节点；404 需求不存在；409 ok:false reason=terminal_status（completed/cancelled）/ reason=not_transitionable（pending_review 等），detail 回带 current_status、`required_scope`（session_only/user_only）与可执行 `suggestion`；500 内部迁移错误（ok:false reason=error，不改状态） |

> 鉴权与 `awaiting-input` 同口径：会话 token 的 repo 须匹配需求、`agent_type` 为 vod/issue 或属于需求绑定场景节点。
> 恢复时清空 `stage`/`owner_agent` 与 `completed_*` 字段（与 reopen 同口径，防旧 stage=done 被展示为已完成）；真实迁移写审计事件（`admin_action`，payload 含 `action=reactivate`、`prev_status`、`new_status`、`actor`、`reason`）；重复调用不重复写事件。
> 失败态也可直接调用 `awaiting-input`（`failed → awaiting_input` 合法迁移）；409 `suggestion` 给出带参数的下一条命令。

### POST /api/issues/{issue_id}/pending-review — Agent 提交阶段审核点（等用户双态·待审核）

> 与 `awaiting-input` 对称：`awaiting_input`=「我要你的输入/澄清」，`pending_review`=「我交付这个决策点，请你审核/拍板」。
> **devops 流水线 Agent**（`agent_type` ∈ `DISPATCHABLE_AGENTS`）在
> 仓库作用域、`review:decide` 动作 scope、owner 门禁均通过后，可显式将 issue 置为待审核，不改 stage。
> **owner 门禁**：`issue.owner_agent` 为具体 devops Agent 时，仅该 owner 的会话可置位（`vod` 作为
> 历史哨兵不拦）；非 owner 会话（如 qa 对该节点）调用返回 403 `review_owner_mismatch`（附 `owner`/`suggested_actions`，零写入），需由 Issue
> 流水线把节点 owner 推进后再重试；非 owner 的审查参与方需留证质疑请改用 `grape issues review-points`。
> CLI：`grape issues pending-review --issue_id {issue_id} --json '{"review_points":"...","references":"..."}' --json-out`（operation_id=`issues_pending-review`）。

> **`--issue_id` 接受纯数字内部 id，或 PR 订阅伪 id（Issue #5246，PR-only 场景）**：数字 id 取值来自
> `grape issues detail --json-out` 返回体的 `issue_id` 字段（首选服务端注入的 `$GRAPE_ISSUE_ID`，同源）——
> 它是平台内部需求卡片 id，**不是 GitCode issue number**（`number`）也不是 GitCode 侧 `id`。
> PR-only 任务（PR 无关联 Issue）的 `GRAPE_ISSUE_ID` 形如 `#pr_<pr_num>_<scene_id>`：服务端按会话 token
> 绑定仓库校验该 PR 订阅事件存在后，建/复用最小审核点载体卡片并置位，detail/status/pipeline 均按同一
> `issue.status` 读回。传空/畸形 id（空段、`abc`、畸形 `#pr_`）时服务端在路由入口前置返回
> **400 `{"detail":{"code":400,"message":"invalid issue_id"}}`**（平台统一信封，见本文件「错误返回」与 `README.md`
> 「错误响应统一格式」）；空 id 拼出的 `/api/issues//pending-review` 同口径，不再落 method-mismatch 兜底 405
> （历史症状：`HTTP 405: request failed` 且无 detail，调用方无法自诊断）。
>
> **PR 维度三形态（Issue #3593，仅对 PR 订阅任务 + 同一 PR 放行）**：
> - **PR 票据 id**：`pr_<PR号>_<场景id>`（或 URL 编码的 `#pr_...`），省略场景时取该 PR 最新订阅票据；API/非 CLI 可直接用。
> - **纯数字 PR 号**：CLI（grape 0.3.4 只收纯数字）用 `--issue_id $PR_NUMBER`，服务端按会话任务归属解析，
>   回执 `resolved_as=pr_number`，审核点同样落在 PR 订阅票据卡片上（`pending_review` / `review_status`）。
> - **显式 `body.pr_number`**（API-only）：非 CLI 调用可显式声明 PR 维度，须与路径数字一致，否则 400；
>   `body.scene_id`（API-only）用于多场景订阅同一 PR 时消歧。
> - 派发侧为 PR 订阅任务注入 `GRAPE_PR_TICKET_ID=pr_<PR号>_<场景id>`（非 CLI 可替代 `GRAPE_ISSUE_ID`），
>   不注入 `ISSUE_NUMBER`/`GRAPE_ISSUE_ID`。跨 PR 或真实 Issue 任务使用 PR 维度 → **403**。
> - **无法承载（票据不存在 / 场景不符）→ 404 降级体**：`detail{reason,pr_ticket_ids,fallback}` 并给出官方
>   降级路径——在 PR 评论中记录待人工判断项，并把 PR 链接写入 `references` 字段（与 #10730 降级分支一致）。
>
> **仅 POST**：上面的收敛只作用于本端点（`POST`）；`GET/PUT/DELETE` 对空路径段的行为保持不变，
> 不会返回 `invalid issue_id`。
> 新版 grape CLI 对非数字且非合法伪 id 的 `--issue_id` 已在本地拦截（grape-cli #1634，随 grape-cli 发版生效）；
> worker 启动会核对 CLI 版本，版本线陈旧时提示升级（不阻断启动）。
> **无法唯一映射时的替代入口（Issue #6197）**：伪 id 对应的 PR 在本仓库无订阅事件时，服务端返回
> 404 降级体 `{"detail":{"code":404,"reason":"pr_ticket_not_found","message":"...","pr_ticket_ids":[],"fallback":{...},"hint":"..."}}`
> （Issue #6197 存在性判定在前、Issue #3593 降级契约；`hint` 含 `pr_subscription_not_found` 语义与替代入口），
> `hint` 明确指出改用 PR 评论承载审核结论（`grape git-repo pulls comments create --number <pr_num>`）。
> 调用方按 `hint` 处置，不要把该 404 当作「无说明报错」重试。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅 `tk_`；`grape_`/JWT → 403） |
| Path | `{issue_id}` string（数字内部 id 或 `#pr_<pr_num>_<scene_id>` 伪 id） |
| Body | `{"review_points": "...", "references": "...(可选，如 PR#/设计文档)", "scene_id": "...(API-only 可选)", "pr_number": 0(API-only 可选)}` |
| 出参 | `{"ok": true, "issue_id": 217, "status": "pending_review", "review_status": "pending_review", "changed": true, "idempotent": false}`（PR 维度另带 `ticket_id`/`pr_number`/`scene_id`/`resolved_as`） |
| 返回 | 200（重复调用幂等，见下）；400 review_points 缺失；403 越权（带 `error_code` + `next_step`，见下）；节点 owner 越权 → 403 detail{error_code:"review_owner_mismatch", owner, agent_type, suggested_actions}（零写入）；404 |

> 鉴权：`agent_type∈DISPATCHABLE_AGENTS` 且 `issue.repo_key == token.repo_key`；
> `issue.owner_agent` 为具体 devops Agent 时仅该 owner 会话可置位（`vod` 哨兵不拦）。效果：
> `active/processing/awaiting_input → pending_review` 原子迁移（`changed` 可观测）、审核点写入任务会话、
> 向本人飞书 bot 发静态卡片「需要你审核确认」（缺配置则跳过）、不改 stage、不终态化（与任务生命周期正交）。
> 用户评论（非 bot）会自动恢复为 processing。
> **403 `error_code` 与 `next_step`（Issue #7056，常见码非穷举）**：
> - `takeover_review_only`：接管 token（`tko_`）不能置位；改用任务会话（`tk_`）。
> - `repo_session_required`：非会话 token；改用 Agent 任务会话。
> - `review_scope_denied`：缺 `review:decide` 动作 scope；改用已登记该 scope 的会话 token。
> - `agent_not_devops`：`agent_type` 不在 devops 白名单；改用流水线 Agent 会话。
> - `repo_scope_missing`：会话 token 未绑定仓库作用域；改用已绑定目标仓库的任务会话。
> - `repo_scope_mismatch`：会话与目标 Issue 不同仓；改用同仓会话（detail 带 `expected_repository`/`actual_repository`）。
> - `takeover_issue_mismatch`：接管 token 绑定的 Issue 与目标不同；对该 Issue 用其自身的接管会话（detail 带 `expected_issue_number`/`actual_issue_number`）。
> - `review_owner_mismatch`：当前节点 owner 是其它 Agent；由 owner 会话调用，或先由 Issue 流水线推进 owner（detail 带 `owner`/`agent_type`/`suggested_actions`/`expected_agent`/`actual_agent`）；非 owner 审查参与方改用 `review-points` 只登记质疑。
> - `pr_review_requires_pr_subscription`：PR 维度审核点仅限 PR 订阅任务会话；改用该 PR 的订阅任务会话，或对真实 Issue 用数字 `issue_id` 调用。
> - `pr_ticket_scope_mismatch`：会话任务属于另一 PR；改用属于目标 PR 的订阅任务会话（detail 带 `pr_number`/`session_pr_number`）。
> **重复调用幂等（Issue #725/#4063/#6361）**：Issue 已处于 `pending_review` 且 `review_points`/`references`
> 与库中快照**等价**（含都为空）时再次调用 → **200 幂等短路**，
> 出参 `{"ok": true, "status": "pending_review", "changed": false, "idempotent": true}`；
> 不重复写会话审核点、不重复发通知。`completed/cancelled` 终态重复调用同样 200 + `idempotent: true`。
> 已处 `pending_review` 但库中快照为空、或本次内容变化时 → **在位刷新**快照并返回 `changed: true`（状态仍为 `pending_review`）。
> CLI/Agent 重复调用处理指引：收到 `idempotent: true` 视为提交已被接受（此前审核点已生效），
> 无需重试、无需换 `issue_id` 兜底；切勿将其当作失败走 405/重试路径。

### POST /api/issues/{issue_id}/review-points — 审查参与方只登记审核点（不决策）

> Issue #7223：非当前待审核节点 owner 的审查参与方（qa/sre/issue/coding）在审查不通过分支登记 Critical/Required 质疑，不做 review 决策、不改 stage/state/owner。
> CLI：`grape issues review-points --issue_id {issue_id} --json '{"review_points":"...","references":"..."}' --json-out`（operation_id=`issues_review-points` → CLI 子命令 `grape issues review-points`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅 `tk_`；`grape_`/JWT/`tko_` → 403） |
| Path | `{issue_id}` int（内部需求卡片 id） |
| Body | `{"review_points": "...", "references": "...(可选，如 PR#/设计文档)"}` |
| 出参 | `{"ok": true, "issue_id": 217, "status": "processing", "review_status": "in_progress", "review_point": {"status": "", "references": "..."}, "changed": true, "idempotent": false}` |
| 返回 | 200（内容等价重复调用幂等）；400 review_points 缺失；403 非审查参与方（`error_code=review_participant_required`）/ 非会话 / 仓库作用域不匹配；404；409 `review_point_not_open`（非审查阶段 / completed/cancelled） |

> 权限矩阵：qa/sre/issue/coding 均可登记，无需等于当前待审核节点 owner；登记只写 `review_points`/`review_refs` 快照，`stage/status/owner_agent` 均不变。
> `issues detail` 的 `review_point.references` 在非 pending_review 状态也会读回最近登记的质疑（优先 `references`，缺省回落 `review_points` 摘要）；`review_point.status` 仍只由 `issue.status` 决定。
> 登记成功与 403 拒绝都落 `review_point` 事件并触发一次面向 Issue 归属人的飞书通知（含 Issue/PR 号、质疑摘要、登记人 `agent_type`）。
> `pending-review` 越权仍返回结构化 403：`{"code":403,"error_code":"review_owner_mismatch","owner":"coding","agent_type":"qa","suggested_actions":[...]}`，并在写任何 issue 字段前拒绝（不会留下 stage=pending_review、references 为空的脏状态）。

### POST /api/issues/{issue_id}/review-pass — Agent 判定审核通过

> CLI：`grape issues review-pass --issue_id {issue_id} --json '{"target":"processing|done","evidence":"..."}' --json-out`（operation_id=`issues_review-pass`）。

| 项 | 值 |
|----|-----|
| scope | **session_only**（`tk_` devops agent，或 `tko_` 接管会话 — Issue #4359） |
| Body | `{"target":"processing", "evidence":"用户确认引用"}` |
| 出参 | `{"ok": true, "issue_id": 217, "status": "processing"\|"pending_review", "changed": true\|false, "result": "passed_processing"\|"pending_review"\|"noop", "reason": ""}` |
| 返回 | 200；400（`target=done`，tk_）；403 鉴权/越权；404 |

> 人工闸：`target=done` 一律不可由 agent 落终态——`tk_` 返回 400、`tko_` 返回 403（`reason=agent_finalize_forbidden`），需求完成只走人工 `confirm-done`。
> 仅 `pending_review` 可退出；`target=processing` → 继续流水线；当前 `stage` 已是流水线末节点（`next=done`）时无下游可续 → 归一为 `pending_review`（等人工确认，不写 `completed`）。幂等（重复调用 200 + `changed:false` + `reason:already_target`）。
> **`tko_`（Issue #4359，review_decide）**：仅放行该 token 自己那条**仍 active**的接管会话，且限定**本仓库 + 本 issue**；跨仓/跨 issue/会话已结束 → 403。只承接 pass/reject，`pending-review` 等其余 session-only 端点仍只认 `tk_`。
> **审计（`tk_` 与 `tko_` 两条路径都写）**：每次决策落 `issue_review_decided`（谁/何时/哪个 issue/pass|reject/target/result/changed/auth_type/task_id），`auth_type` 可区分决策来源；审计写失败只告警、不回滚已落地的状态（响应仍按真实变更返回 200）。

### POST /api/issues/{issue_id}/review-reject — Agent 判定审核未通过

> CLI：`grape issues review-reject --issue_id {issue_id} --json '{"target":"processing|awaiting_input","reason":"..."}' --json-out`（operation_id=`issues_review-reject`）。

| 项 | 值 |
|----|-----|
| scope | **session_only**（`tk_` devops agent，或 `tko_` 接管会话 — Issue #4359） |
| Body | `{"target":"processing"\|"awaiting_input", "reason":"打回原因"}` |
| 出参 | `{"ok": true, "issue_id": 217, "status": "processing"\|"awaiting_input", "changed": true\|false, "result": "rejected_processing"\|"rejected_awaiting_input"\|"noop"}` |
| 返回 | 200；403 鉴权/越权；404 |

> 仅 `pending_review` 可退出；默认 `processing`（打回继续改）；`awaiting_input`（转澄清）。幂等。
> `tko_` 的授权范围与 `review-pass` 相同（仅本仓+本 issue、仅自己那条 active 接管会话、仅 pass/reject）；每次决策（`tk_` 与 `tko_`）都写审计 `issue_review_decided`，写失败只告警不回滚状态。

### POST /api/issues/{issue_id}/attachments — 上传附件

> CLI：grape issues upload attachment --issue_id {issue_id} --file {path} --json-out（operation_id=issues_upload_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| Body | `multipart/form-data`，字段 `file` |
| 出参 | `{"url": "...", "filename": "...", "size": N}` |
| 返回 | 200；400 类型/大小超限；403；404 |

### GET /api/issues/{issue_id}/attachments — 列出附件

> CLI：grape issues delete attachment 同组；列出附件无独立命令（API/前端使用），或经 detail 富化字段。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{issue_id}` int |
| 出参 | `{"attachments": [{"filename", "url", "size", ...}]}` |
| 返回 | 200；403；404 |

### DELETE /api/issues/{issue_id}/attachments/{filename} — 删除附件

> CLI：grape issues delete attachment --issue_id {issue_id} --filename {filename} --json-out（operation_id=issues_delete_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int、`{filename}`（UUID 名） |
| 出参 | `{"ok": true, "message": "已删除"}` |
| 返回 | 200；400 非法文件名；404 附件/需求不存在；403 |

### POST /api/issues/attachments/pre-upload — 建单前临时附件上传

> CLI：`grape pre upload attachment --repo_key {repo_key} --file {path} --json-out`（operation_id=pre_upload_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Query | `repo_key`（必填，目标仓库） |
| Body | `multipart/form-data`，字段 `file` |
| 出参 | `{"url": "...", "filename": "...", "safe_name": "...", "size": N}` |
| 返回 | 200；400 repo_key 缺失/类型或大小超限；401；403 非本仓成员 |

> 写面归属校验：`require_repo_access` 校验调用方对该仓库有访问权；成功后落 `issue_attachment_pre_uploaded` 审计（repo_key/safe_name/size）。返回的 `safe_name` 在创建 Issue 时精确关联。

### DELETE /api/issues/attachments/pre-upload/{filename} — 删除建单前临时附件

> CLI：`grape pre delete attachment --repo_key {repo_key} --filename {filename} --json-out`（operation_id=pre_delete_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{filename}`（32 位十六进制 UUID 文件名 + 扩展名） |
| Query | `repo_key`（必填，目标仓库） |
| 出参 | `{"ok": true, "message": "已删除"}` |
| 返回 | 200；400 非法文件名/repo_key 缺失；401；403 非本仓成员；404 附件不存在 |

> 写面归属校验与审计同 pre-upload（落 `issue_attachment_pre_deleted`，detail 含 repo_key/filename）。

### GET /api/issues/{owner}/{repo}/comment-attachments/proxy — 评论附件只读代理

> CLI：`grape proxy comment attachment --owner {owner} --repo {repo} --url {url} --exp {exp} --sig {sig} --json-out`（operation_id=proxy_comment_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（JWT/`grape_`；有效签名地址免登录） |
| Path | `{owner}`、`{repo}` |
| Query | `url`（必填，`https://gitcode.com/user-attachments/` 白名单前缀）、`exp`、`sig`（短 TTL 签名） |
| 出参 | 二进制流（`application/octet-stream`，`Content-Disposition: attachment`，`X-Content-Type-Options: nosniff`，`Cache-Control: no-store`） |
| 返回 | 200；400 非法附件地址；401 无签名且未认证；403 无仓库权限；502 代理凭据或上游失败 |

> 访问控制：短 TTL 签名（Agent 只读临时地址）**或** 已认证用户 + 该仓库访问权限；响应头强制附件下载，杜绝跨仓 IDOR 与平台域 XSS。

---

## 错误返回（全端点通用）

> 格式与全量状态码契约见 `README.md`「错误响应统一格式」；`detail.message` 英文。

| 码 | message（英文） | 场景 |
|----|--------------|------|
| 400 | Bad Request / Invalid parameter | 创建时仓库/标题/描述缺失等参数错误 |
| 401 | Unauthorized | 未认证 / token 失效 |
| 403 | Forbidden | 无权限（含 session token 不适用于账户类端点） |
| 404 | Not Found | Issue #N 不存在 |
| 409 | Conflict | 创建时同标题 Issue 已存在 |
| 502 | Bad Gateway | GitCode 创建 Issue 失败 |

```json
{"detail": {"code": 404, "message": "Not Found"}}
``
s）

> 对外公开，认证：`get_current_user_or_api_key`（JWT 会话 / 会话 token（`tk_`）/ API Key 任一）。
> scope（x-token-scope）：仓库列表/详情/事件/pipeline/`GET status`（读）= **dual**；
> `mine`（个人维度）、`create`（创建人=调用者）与全部**操作/写类**（start/`PUT status`/confirm-done/cancel/resume/pipeline/clarify/attachments 写）
> = **user_only**（`tk_` → 403）——避免 Agent 任意改写需求状态干扰 pipeline。
> 以 **Issue 为中心**聚合：pipeline 阶段（`stage`）+ 需求中心状态（`status`）+ 事件流（`events`）+ 路线图（`pipeline`）。
> 设计：`docs/weekly-03/issues-api-design.md`。
> **CLI 映射**：CLI 命令由 **`operation_id`** 派生——`{根组 issues}_{动词}` → `grape issues <动词>`；
> 查命令：`grape issues -h` / `grape issues <动词> -h`。参数与 API path/query/body 对应（`--owner/--repo/--number/--issue_id/--json/--file/--json-out`）。
> `--json` = JSON 请求体（或 `@file.json`）。

## 概念速览

> 参考：`docs/weekly-03/issues-api-design.md` §一（含两个同名 Task 的澄清）。

| 概念 | 本质 | 载体 | 判别关键 |
|------|------|------|----------|
| **Issue（需求）** | **grape 的需求单元（`#N`）**，pipeline 的**主对象**；需求中心每条记录即一个 Issue，映射到 GitCode/GitHub 等平台的 issue | `issue` 表（`issue_number` 关联平台） | **`stage`**（pipeline 视角）+ **`status`**（需求中心视角） |
| **Event** | 一次触发动作（webhook/A2A），pipeline 的**执行单元** | `events` 表（`seq` 唯一） | **`seq`** |
| **Task（执行实例）** | 一次 **Agent 引擎执行**，Event 的具体落地 | `agent_tasks` 表（`event_seq` 关联） | **`task_id`**（`t_` 前缀） |

> - **Issue 双状态**：`stage`（机器驱动，vod/issue/coding/qa/sre/pending_review/done）由 pipeline 推进；
>   `status`（用户可读，active/processing/awaiting_input/pending_review/completed/cancelled）由 `stage` 映射同步，
>   但 `awaiting_input / completed / cancelled` 可由用户操作直接设置（更高优先级）。两者同存 `issue` 表。
> - **task complete ≠ Issue 完结**：`POST /api/tasks/complete` 完成的是某次引擎执行（对应 Event 的 `event_seq`），
>   不代表需求完结。**Issue #656 起需求完结默认自动化**：流水线**末节点完成且无阻断**（全部节点最新事件
>   completed、无 failed）时服务端自动结单——`stage=done`、`status=completed`、`completed_at` 落库，并联动
>   关闭 VCS Issue（bot token，降级不阻断）；存在 failed 阻断时回退 `pending_review`。人工确认
>   （`confirm-done` / `status` 操作）仅用于显式待确认场景（见下方 confirm-done 说明）。
> - 接口中的 `task_status` 字段即 `issue.status`（需求中心状态）。

---

## GET /api/issues/mine — 我的需求列表（需求中心·个人维度）

> CLI：`grape issues mine`（operation_id=`issues_mine`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_` API Key / JWT；`tk_` → 403） |
| Query | `status`（active/processing/awaiting_input/pending_review/completed）、`repo_key`（可选，按仓库过滤）、`sort_order`（可选，desc/asc）、`mode`（可选，default=状态优先/time=纯时间序）、`created_by_me`（可选）、`assignees`（可选，逗号分隔创建人） |
| 出参 | `{issues: Issue[], sort_order, mode}`（跨仓库，user_id=当前用户） |
| 返回 | 200；401 未认证；403 session token |

> 富化字段：`scene_id/scene_name/stage/is_running/agent_statuses`。若响应含 `statuses`/`node_status` 数值码：0=pending 1=running 2=completed 3=failed 4=cancelled 5=skipped（详见 `GET /api/issues/{issue_id}/pipeline` 说明）。
> 个人维度查询依赖调用者身份（`user_id` 过滤）——session token（`tk_`）无个人语义，故禁。

---

## GET /api/issues/{owner}/{repo} — 仓库 Issue 列表（含阶段/状态/富化聚合）

> CLI：`grape issues list`（operation_id=`issues_list`，仓库参数由 CLI `--owner/--repo` 传入）。

> 归一：仓库「全部」视图的**唯一入口**（收编原 `/api/issues/repo/{owner}/{repo}`，见 `issues-list-merge-design.md`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{owner}` / `{repo}` 仓库 |
| Query | `status`（active/processing/awaiting_input/pending_review/completed/cancelled/failed；**精确匹配 issue.status，不并入终态桶**）、`statuses`（可选，逗号分隔多状态；与 `status` 同时给出时以 `statuses` 为准，`status` 被忽略——不是取交集）、`sort_order`（desc/asc）、`mode`（default=状态优先/time=纯时间序）、`assignees`（逗号分隔创建人）、`include_deleted`（可选，默认 false；`1`/`true` 时返回 VCS 侧已删除的台账卡片供审计，见 Issue #995）、`include_synthetic`（可选，默认 false/0；默认过滤合成订阅卡 `is_synthetic=true`（`issue_number` 为 0/空），传 `1`/`true` 返回并标记 `is_synthetic`/`synthetic_kind`，见 Issue #6550）、`fields`（可选，默认 `full`；`basic` 为查重轻量投影，仅返回 `number`/`title`/`state`/`status`，见 Issue #7789） |
| 出参 | `{issues: Issue[], total: int}`（不限 user_id；默认不含 VCS 侧已删除卡片） |
| 返回 | 200；401 未认证 |

> 仓库列表为公开只读聚合（对齐原 `issues_list` 行为，无仓库权限门禁）。
>
> **Issue #4162：`events_count` 读失败可区分**——事件聚合读失败时卡片
> `events_count` 仍为 0，但同时带 `events_read_error: true`；调用方据此区分
> 「确实没有事件」与「本次读不到事件」（同一标识也出现在 `issues detail`、
> `issues pipeline`、`tasks/current` 出口，口径一致）。
>
> **Issue #4923：`status` 精确过滤语义**——单值 `status` 为 `issue.status` 精确匹配，
> completed/failed/cancelled 各自独立、**不再归并为终态桶**；同一过滤同时作用于并入的
> PR 伪卡片，故 `status=<x>` 与 `statuses=<x>` 返回集合一致。`status` 与 `statuses`
> 同时给出时按 `statuses` 优先（互斥判定，**不取交集**）：`status=cancelled&statuses=completed`
> 等价于 `statuses=completed`。
>
> **Issue #995：VCS 存在性过滤**——服务端按 provider（`gitcode:`/`github:` 分别对齐）批量拉取 VCS issue 编号
> （进程内 TTL 缓存 300s）并回写 `issue.vcs_exists`，默认隐藏 `vcs_exists=0`（VCS 侧 404）的卡片；
> 分页模式 `total`/`has_more` 与过滤后集合一致。VCS 校验失败时 fail-open：卡片照常返回并标
> `vcs_check=unavailable`。传 `include_deleted=1` 可返回被隐藏卡片并标 `is_vcs_deleted=true`。
> **Issue #6550：合成订阅卡过滤**——默认排除 `is_synthetic=true` 的合成卡（如 `issue_number` 为 0/空的 assignee 订阅卡；`pr_*` 载体行本就不在列表）；过滤进同一 WHERE，分页 `total`/`has_more` 与过滤后集合同口径。传 `include_synthetic=1` 返回并标记 `is_synthetic`/`synthetic_kind`。PR 订阅伪卡片（`is_pr_event`）不受影响。

Issue 对象字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `number` | int/string | 可用标识（恒非 null）：真实卡为 VCS Issue 编号（等同 `issue_number`）；合成卡为稳定引用 `synthetic:<kind>:<card_id>` |
| `state` | string | 卡片生命周期态：真实卡 `open`/`closed`，合成卡 `synthetic` |
| `incomplete` | bool | 编号不可用于真实查重/关联（合成卡或非原生 ident）时为 true，供 CLI 输出告警 |
| `id` | int | **台账卡片 id**（`issue.id`，即 `/api/issues/{issue_id}/...` 操作入参），**不是** VCS 编号 |
| `issue_number` | int | **VCS 侧 Issue 编号**（GitCode/GitHub），与 `grape git-repo issues get --number` 同口径；与 `id` 不可互用 |
| `vcs_exists` | bool | VCS 侧是否仍存在该编号（`false`=已删除） |
| `is_vcs_deleted` | bool | `= !vcs_exists`，便于前端/Agent 直接判定 |
| `vcs_check` | string | 卡片级校验结果：`ok`=已确认存在/已确认删除；`unavailable`=该校验失败或单卡复核 unknown（fail-open，卡片未隐藏） |
| `title` | string | 标题 |
| `status` | string | 需求中心状态（active/processing/awaiting_input/pending_review/completed/cancelled） |
| `stage` | string | pipeline 阶段（vod/issue/coding/qa/sre/pending_review/done） |
| `assignee` | string | 责任人（GitCode 用户名） |
| `scene_id` / `scene_name` / `scene_source` | string | 开发场景（vod / repo_default） |
| `is_running` | bool | 是否有运行中的 agent |
| `agent_statuses` | array | 各 agent 状态摘要 |
| `is_subtask_mode` | int | 0/1 多任务模式 |
| `parent_issue_id` / `parent_issue_number` | string/int | 父任务 |
| `events_count` | int | 该 Issue 事件数 |
| `latest_event` | object? | 最新事件（seq 升序末条） |
| `is_synthetic` | bool | 是否为合成订阅卡（默认列表已过滤；`include_synthetic=1` 时可见） |
| `synthetic_kind` | string | 合成类型：`assignee_subscription`=0 号 assignee 订阅卡 / `pr_subscription`=PR 订阅伪 id 载体卡 / 空串=真实 Issue（见 Issue #6550） |

> 空仓库返回 `{"issues": [], "total": 0}`。

---

## POST /api/issues/{owner}/{repo} — 创建 Issue（对外统一创建入口）

> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）。
> CLI：`grape issues create`（operation_id=`issues_create`；**并非 `/api/issues/create`**，见 README「CLI 命令映射」）。
> 创建 GitCode Issue + 建档 + 触发 pipeline（创建人 = 调用者本人，故 session token 不适用）。

请求头：`Content-Type: application/json`

请求体：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `title` | string | ✅ | 任务/Issue 标题 |
| `description` | string | 否 | 任务描述（将成为 Issue body） |
| `repo_key` | string | 否 | 仓库（缺省按 `{owner}/{repo}` 拼） |
| `assignee` | string | 否 | 责任人 GitCode 用户名，默认当前用户 |
| `priority` | int | 否 | 企业空间优先级 ID（正整数）。仅原生声明映射的平台（GitCode 企业空间）支持并转发为 `issue_severity`；其它平台显式传值返回 422，不再静默落默认值。省略=平台默认 |
| `issue_type` | string | 否 | 企业空间 Issue 类型名（非空字符串，需与空间高级 Issue 设置一致）。仅 GitCode 企业空间支持；其它平台显式传值返回 422。省略=平台默认 |
| `scene_id` | string | 否 | 关联场景 ID |
| `is_subtask_mode` | int | 否 | 0/1 多任务模式 |
| `pr_intervention` | object | 否 | Issue #6789 介入建单上下文：`pr_number`/`event_seq`/`round`/`failed_version`/`current_version`/`action`/`target`/`acceptance`，缺失轮次/版本返回 400；同 (PR, 失败事件) 已有介入单时复用不重复建单 |

出参：

```json
{
  "ok": true,
  "issue_id": 101,
  "task_id": 101,
  "issue_number": 5,
  "created": true,
  "assignee": "Jason7602",
  "is_subtask_mode": 0,
  "message": "任务已创建（Issue 已同步）"
}
```

> `issue_id`（= `task_id` 兼容别名）为**需求卡片 id（issue.id）**，非执行实例 id。返回：200 成功；400 仓库/标题/描述缺失或编码完整性校验失败（见下）；409 同标题 Issue 已存在；422 建单后 priority/issue_type/正文回读未落地（附已建 Issue 号；回读通道不可用仅告警并保留成功结果）；502 建 GitCode Issue 失败。
> **编码完整性校验（Issue #7537）**：`title`/`description` 中去空白后长度 ≥8、`?` 占比 ≥0.5、最长连续 `?` ≥4 且不含 CJK 字符（`[\u4e00-\u9fff]`）时，视为非 ASCII 内容被静默替换为 `?` 的疑似编码丢失 payload，入口返回 **400** `{"detail":{"code":"issue_text_encoding_lost","message":"...","hint":"..."}}`（含 `reason` 同码与修复提示），**不建单、不写事件、不触发流水线**。请将请求体写入 UTF-8 文件后用 `grape issues create --json-file <path>` 提交，或在 Windows 控制台先切换 UTF-8 输出编码（`chcp 65001` / `PYTHONIOENCODING=utf-8`）再重试；正常中文、英文偶发 `?` 与 URL query 不受影响。

---

## GET /api/issues/{owner}/{repo}/{number} — 单个 Issue 详情

> CLI：grape issues detail --owner {owner} --repo {repo} --number {number} --json-out（operation_id=issues_detail）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{owner}` / `{repo}` / `{number}` 仓库 + Issue 编号 |
| 出参 | `{...Issue 字段, state, labels, events: Event[], pipeline: Pipeline, synced_by_fallback?, events_read_error?, data_scope?, duplicate_card_count?, duplicate_card_ids?}` |
| 返回 | 200 成功；403 仓库未托管/未关联（`error_code=REPO_NOT_MANAGED`，见下）；404 Issue 不存在（含语义区分，见下）；401 未认证 |

> **未托管仓库前置校验（Issue #5413）**：解析出仓库后、读取平台台账聚合与 VCS 兜底之前，
> 先校验仓库是否已在平台托管/关联。未托管/未关联 → **403**，错误体含
> `error_code=REPO_NOT_MANAGED`（`reason=repo_not_managed`），`message` 明确「仓库未托管/未关联」，
> `suggestion` 提示先托管/关联仓库，或改用 `grape git-repo issues get` 直连读取。
> 已托管仓库不受影响：台账确无该 Issue 时仍按下方「404 语义区分」返回
> `issue_not_found`（含 `Retry-After` 头）。`grape git-repo issues *` 直连链路行为不变。

> **`body` / `task_description`（Issue #7048）**：`Issue` 字段新增 `body` 与 `task_description`，
> 均取台账 `issue.task_description`（关闭单同样返回，不再因缺带 title 的事件而退化为空正文）。
> VCS 兜底补建分支取远端 Issue 的 `body`/`description`；`issue_state` 过渡期兜底表无这两列，
> 命中该兜底行时 `body=""`。

> **events_count 一致性（Issue #4162）**：`events_count` = 本地 events 条目数，与
> `issues events`（total）同口径同源；VCS 兜底分支不再硬编码 `events_count=0/events=[]`——
> 本地存在该 number 的事件时收窄重查回填真实条数与事件（无事件才为 0）。DB 聚合读失败
> 经收窄重查仍失败时，响应携带 `events_read_error: true` 可区分标识（不伪装成「0 条」假阴性）。
> **seq 来源 / 读数时点（Issue #4162 / #5378）**：`events[]` 条目带 `seq_source: "live"`（本部署
> events 表全局单调序号，与 `events list/detail` 同一序列，可按 seq 精确互查）。顶层另带
> `seq_source`（stage/owner_agent/events 的 live 读数域）、`seq_sources`（pipeline 参与域）、
> `as_of`（读数时点）与 `latest_seq`（live 域最新事件序号）。`pipeline.segments[]` 保留各自
> `seq_source: "live"`（events 表重构）或 `"archive"`（event.json 档案，另属一个序列域，不得与
> 本地 seq 混淆）；live 与 archive 并存时默认跨域合并（`pipeline.seq_source=merged`），不再
> archive 短路。可用 query `seq_domain=auto|live|archive|merged` 显式选择读数域；读数域未包含
> 最新 live 事件时 `seq_domain_mismatch=true`，原因见 `seq_domain_mismatch_reasons`。

> **轻量视图（Issue #7840）**：可选 query `summary=true`（默认 false）投影 events 与 pipeline segments——events 保留 `seq`/`event_type`/`status`/`conclusion`/`failure_info.error_code`，省略与结论重复的 `result` 正文；segments 仅保留摘要与 `task_ref`/`result_ref` 等引用，并裁剪 progress 长串。可选 `fields` 为逗号分隔的 `events.<field>`/`segments.<field>` 白名单（如 `fields=events.seq,events.status,segments.output.conclusion`），非法字段返回 400 `INVALID_FIELDS`。不传新参数时响应与原有行为完全一致。

> **404 语义区分与兜底解析（Issue #667）**：内部三表（issue/issue_state/events）未命中时，服务端按
> `owner/repo + number` 调 VCS API 核实 Issue 存在性：存在 → 自动补建内部需求卡行并正常返回
> （出参带 `synced_by_fallback: true`）；404 detail 含 `reason` 字段——
> `reason=issue_not_found`（VCS 侧亦无此 Issue，可能已删除，属预期 404）与
> `reason=internal_sync_missing`（VCS 无法核实且内部缺行，`suggestion` 提示稍后重试/检查 webhook 同步链路）。
> **无需求卡片语义（Issue #7460）**：Issue 存在但平台无需求卡片行（VCS 侧存在的纯 VCS
> Issue，或仅有事件无 `issue` 卡片行）时仍返回 200（VCS 投影/事件仍可读），并带顶层
> `code: "not_requirement_card"` 与 `requirement_card: {exists: false, issue_number,
> source: "vcs"|"ledger"}`，与 404 `issue_not_found`（不存在）、404 `internal_sync_missing`
> （存在性无法核实/查询失败）三态可编程区分。
>
> Agent 侧降级指引：命中 `issue_not_found` 不再重试；命中 `internal_sync_missing` 可短暂重试一次，
> 持续失败再走人工排查。

> **`issue_id` 字段与两套 id 体系（Issue #569）**：出参含 `issue_id`（issue 表主键，**平台内部需求卡片 id**），
> 可直接作 `awaiting-input` / `pending-review` / `review-pass` 等的 `--issue_id`（首选服务端注入的
> `$GRAPE_ISSUE_ID`，与本字段同源）；`number` 是 **GitCode 侧 Issue 编号**，与内部卡片 id 不同；
> `grape git-repo issues get` 返回的 `id` 是 **GitCode 侧 id**，与平台内部 id **不可混用**——
> 严禁把 `number` 或 GitCode 侧 `id` 传入 `--issue_id`（否则 404/403）。无 issue 卡片行（过渡期兜底）时
> `issue_id` 为 null，此时用 `$GRAPE_ISSUE_ID`。

> **顶层 `state` / `labels`（Issue #4092）**：出参与 `git-repo issues get` 同数据源、同口径原值
> （不做二次归一）——单次 `issues detail` 即可复核 Issue 状态与标签，不必再补 1-2 次
> `git-repo issues get`。VCS 通道不可用/无可用 token 时降级为 `state=""`、`labels=[]`
> （字段恒在场，详情主链路不失败）；本地未命中转 VCS 兜底出口同样带 `labels`。

`events` 结构（seq 升序）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `seq` | int | 事件唯一序号 |
| `event_type` | string | issue_opened / issue_comment / pull_request_updated / ... |
| `agent_type` | string | vod / issue / coding / qa / sre |
| `title` | string | 事件标题（缺省取 event_type） |
| `actor` | string | 触发人 |
| `summary` | string | 摘要 |
| `status` | string | completed / running / failed / skipped |
| `created_at` | string | 事件时间（已格式化） |

`pipeline` 结构：

| 字段 | 类型 | 说明 |
|------|------|------|
| `issue` | object | 关联 Issue（number） |
| `summary` | string | pipeline 汇总 |
| `status` | string | 终态 |
| `segments` | Segment[] | 分段链（seq/agent/event_type/status/runtime/skill/output）；每段带 `seq_source`（live/archive）、`status_source`（`events.status` / `archive`）与段级 `as_of`（与顶层同源）；同 seq 以 live（events 表）为权威，状态口径与 `events list` 终态一致（Issue #6027 / #7616） |
| `seq_source` | string | 读数域：`live` / `archive` / `merged`（Issue #5378） |
| `seq_sources` | string[] | 参与读数的域（如 `["archive","live"]`，Issue #5378） |
| `as_of` | string | 本次读数时点（UTC ISO，Issue #5378） |
| `latest_seq` | int\|null | 所读域最新序号（merged 取 live 最新，Issue #5378） |
| `live_latest_seq` / `archive_latest_seq` | int\|null | 两域各自最新序号，供跨域对账（Issue #5378） |
| `seq_domain_mismatch` | bool | 读数域未包含最新 live 事件（如 archive-only 而 live 有新事件，Issue #5378） |
| `seq_domain_mismatch_reasons` | string[] | 显式原因枚举（Issue #5378） |

> Issue #5378：live 与 archive 并存时默认跨域合并（`seq_source=merged`，各段保留 `seq_source`），
> 不再 archive 短路覆盖 live；无 live 事件时降级 archive，无档案时由 `events` 表重构。
> Issue #6027：跨域合并时同一 seq **以 live（events 表）为权威**（archive 快照的 `running`
> 不会覆盖 live 已落库的 `completed`/`failed`），`segments[].status` 与 `events list` 终态一致。
> Issue #7616：`segments[].status` 由对应 seq 的非空 `events.status` 唯一权威派生，事件进入终态后
> 下一次请求即刷新；`status_source` 区分权威来源（live 段 `events.status`，无 live 对应或 live
> status 为空的归档历史段 `archive`），段级 `as_of` 与顶层 `as_of` 同源。状态权威独立于所选
> 读数域：即使显式 `seq_domain=archive`，同 seq 归档段的 status 仍取非空 `events.status`
> （`seq_source` 保留 `archive`，`status_source` 标 `events.status`），空 live status 不覆盖归档状态。

---

## GET /api/issues/{owner}/{repo}/{number}/events — 该 Issue 的事件列表

> CLI：grape issues events --owner {owner} --repo {repo} --number {number} --json-out（operation_id=issues_events）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（`grape_`/JWT/`tk_`）；`tk_` 限定其绑定仓库（跨仓库 → 403） |
| Path | `{owner}` / `{repo}` / `{number}`（`5` 或 `#5` 均可，`#` 需 URL 编码 `%23`） |
| 出参 | 非空：`{events: Event[], segments: Event[], total: int}`；空事件流：`{events: [], segments: [], total: 0, events_count: 0, source: "ledger"\|"vcs"}`；无平台需求卡片时（空/非空均适用）另带 `code: "not_requirement_card"` 与 `requirement_card`；读失败：`{events: [], segments: [], total: 0, read_error: true}` |
| segments[].output | `{actions, conclusion, artifacts, next_step, issue_summary}`（来自 events.structured_output，无则省略） |
| segments[].logs | 执行消息列表（来自 events.agent_logs） |
| 返回 | 200（含空事件流）；403（tk_ 跨仓库）；404 Issue 不存在（`detail.error_code` 区分 `issue_not_found` / `internal_sync_missing`）；401 未认证 |

> **total 一致性与 seq_source（Issue #4162）**：`total` 与 `issues detail.events_count` 同口径
> 同源（本地 events 条目数，seq 升序）；`events[]`/`segments[]` 条目带 `seq_source: "live"`
> ——seq 为本部署 events 表全局单调序号，与 `events list --seq` / `events detail` 精确互查
> 同一事件。DB 聚合读失败经收窄重查仍失败时，响应携带 `read_error: true`（区分读失败与真 0 条）。

> **空事件流、无需求卡片与不存在（Issue #6168 / #7460）**：Issue 存在但无事件时返回 200 空事件流
> （`total=0`、`events_count=0`、`source=ledger|vcs`），调用方据此区分「无事件流」与
> 「不存在」。events 响应无论空事件流或非空事件，只要平台无 `issue` 需求卡片行均另带
> `code: "not_requirement_card"` 与 `requirement_card: {exists: false, issue_number,
> source: "vcs"|"ledger"}`（与 `issues detail` 同口径；`source=vcs` 表示仅 VCS 侧存在，
> `source=ledger` 表示仅有事件/兜底状态行无 `issue` 卡片行）。仅 VCS 侧明确无此 Issue 时
> 返回 404 `error_code=issue_not_found`（带 `Retry-After` 退避头）；存在性无法核实（查询失败）
> 时返回 404 `error_code=internal_sync_missing`，与 `issues detail` 同口径。

> 仅返回该 Issue 的事件，seq 升序；只读聚合，不影响 issue_state/events。该接口是事件数据在
> Issues 主题下的按 Issue 聚合视图（operation_id=`issues_events`，CLI 根组为 `issues`）。

---

## GET /api/issues/{owner}/{repo}/{number}/pipeline — Issue pipeline 路线图

> CLI：grape issues pipeline --owner {owner} --repo {repo} --number {number} --json-out（operation_id=issues_pipeline）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{owner}` / `{repo}` / `{number}` |
| 出参 | `{issue: object, summary: string, status: string, segments: Segment[], events_read_error?}` + Issue #539 可选业务状态字段（见下） |
| 返回 | 200 成功；404 Issue 不存在；401 未认证 |

> **Issue #4162：读失败不伪装 404**——事件聚合读失败（收窄重查仍失败）时返回
> 200 + `events_read_error: true`（`segments` 可能为空，语义是「读不到」而非
> 「Issue 不存在」）；archive 档案段的 `seq_source=archive` 仍照常下发。

> **Issue #5378：读数域 + 读数时点**——顶层新增 `seq_source`（`live`/`archive`/`merged`）、
> `seq_sources`、`as_of`、`latest_seq`、`live_latest_seq`/`archive_latest_seq`；`segments[]`
> 各自保留 `seq_source`。live 与 archive 并存时默认跨域合并，不再 archive 短路覆盖 live；
> 可用 query `seq_domain=auto|live|archive|merged` 显式选择。读数域未包含最新 live 事件时
> `seq_domain_mismatch=true`，原因见 `seq_domain_mismatch_reasons`（与 #4902 completion
> `mismatch` 分字段，语义不混用）。

> **轻量视图（Issue #7840）**：可选 query `summary=true`（默认 false）将 segments 投影为摘要与 `task_ref`/`result_ref` 等引用，省略大段正文并裁剪 progress 长串；可选 `fields` 为 `events.<field>`/`segments.<field>` 逗号分隔白名单，非法字段返回 400 `INVALID_FIELDS`。

`segments[].output`：

| 字段 | 类型 | 说明 |
|------|------|------|
| `conclusion` | string | 结论 |
| `next_step` | string | 下一步 |
| `actions` | string[] | 动作清单 |
| `artifacts` | string[] | 产出/标识 |
| `issue_summary` | string | 一句话摘要 |
| `task_ref` | object | Issue #539 可选：阶段关联 runtime 任务引用 `{task_id, task_status, query_path}`；无关联任务 → `{task_id: null, task_status: "unavailable", query_path: ""}` |
| `result_ref` | object | Issue #539 可选：阶段结果引用 `{status}`，`status` 枚举：`available`（附脱敏 `summary`）/ `pending`（任务在途）/ `unavailable`（无结果或不可读）。`query_path` 指向 `GET /api/runtime/tasks/{task_id}/status`（授权后可查全量） |

**Issue #539 语义澄清与新增顶层字段**：顶层 `status` 仅表示**事件执行结束**（如 `completed` = 最后一个事件执行完毕），不代表需求已确认或生产发布完成。需求级业务状态由以下可选字段独立暴露：

| 字段 | 类型 | 说明 |
|------|------|------|
| `issue_stage` | string | 需求当前阶段（issue.stage，issue_state 兜底） |
| `issue_task_status` | string | 需求中心状态（issue.status） |
| `review_status` | string | 需求级业务状态枚举：`pending_review`（待人工确认）/ `completed`（含生产发布完成）/ `cancelled` / `awaiting_input` / `in_progress`（流水线执行中，生产尚未开始）/ `unknown`（无法判定，显式标注） |

> 典型场景：SRE（末节点）执行完成后需求进入 `pending_review` 待人工确认，此时顶层 `status=completed` 仅表示事件执行结束，`review_status=pending_review` 才表示需求仍等待人审/发布（真实样本 #428）。旧字段语义与结构不变，新增字段均为可选，旧客户端无破坏；摘要仅含脱敏 conclusion，不透出受限日志与凭据。

> Issue #5378：live（events 表）与 archive（event.json 档案）并存时默认跨域合并
> （`seq_source=merged`，各段保留 `seq_source`），不再 archive 短路；可用 `seq_domain` 显式
> 选择单域。无 live 事件时降级 archive，无档案时由 `events` 重构。

---

## Issue 操作（按 `{issue_id}` 定位）

> CLI：`grape issues <动词>`（`grape issues start / status / confirm-done / cancel / resume / clarify ...`，
> 由 operation_id 派生，见 README「CLI 命令映射」）。
> `{issue_id}` = `issue.id`（需求中心列表返回的 `id` 字段）。
> scope：`status 读（GET）` = **dual**；`start` / `status 写（PUT）` / `attachments 读` = **user_only**；
> `confirm-done` / `cancel` / `resume` / `pipeline` / `clarifications` / `clarify` / `attachments 写` = **user_only**（`tk_` → 403）。
> ⚠️ 操作/写类端点一律 **user_only**：`issue.status` 是需求中心用户可读状态（awaiting_input/completed/cancelled
> 可用户直接设置，高优先级），放行 Agent（`tk_`）任意改动会与 pipeline 驱动的 `stage` 脱钩、干扰任务执行。
> 通用错误：404 需求不存在 / 403 无权 / 401 未认证。

### POST /api/issues/{issue_id}/start — 打开会话

> CLI：grape issues start --issue_id {issue_id} --json-out（operation_id=issues_start）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | `{"status": "active"}`（仅校验归属并返回当前状态，不翻转状态） |
| 返回 | 200；403 非本人需求；404 需求不存在；401 |

> 「去对话」入口：跳转 Chat 前调用，确认可访问并取当前状态。纯前端导航预检，Agent 执行期无此场景，故不对外放开 `tk_`。

### GET /api/issues/{issue_id}/status — 查询状态（轮询）

> **GET 轮询（issues_status_get）无独立 CLI 子命令**：grape issues status 仅暴露 PUT 迁移（issues_status）——轮询用 grape issues detail/grape issues events 的 status 段或前端。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{issue_id}` string（数字内部 id 或 `#pr_<pr_num>_<scene_id>` 伪 id） |
| 出参 | `{"id", "status", "repo_key", "issue_number", "title", "completed_reason", "completed_at", "review_point", "review_status", "source", "fallback_reason", "task_status", "task_issue_id", "status_source", "status_updated_at", "status_conflict", "as_of", "inflight_event", "last_failed_event", "current_event", "current_event_seq"}` |
| 返回 | 200；404 需求不存在；401 |

> **缺台账回退（Issue #7048 AC-4）**：`issue` 无该卡片行时，PR 订阅伪 id 先按
> `agent_tasks.issue_id=#pr_<pr_num>_<scene>` 精确命中请求 scene 的任务态；该键无任务行
> 才按 PR 号前缀回退到该 PR 的任一 scene，前缀为字面锚定的 `#pr|<pr_num>|_*`（ESCAPE '|'，
> `_` 不作通配，避免 `#pr_12_*` 命中 `#pr_123_*`）。响应 200 且
> `source="fallback"`、`fallback_reason="issue_ledger_missing"`；`task_status`/
> `task_issue_id`（实际命中的任务键，用于识别是否回退到其它 scene）/`status_source`/
> `status_updated_at`/`status_conflict` 为任务行的读时投影（口径同 `events detail`）。
> 回退分支无台账行，`title`/`stage` 为空串。
> 数字入参是内部卡片主键，缺台账行时无法映射 Issue 编号，仍 404（不把主键当编号，避免返回同号其它 Issue）；
> 无任务态可回退亦 404。正常台账命中时 `source=""`、`task_status=null`、`task_issue_id=""`。
> **在途优先（Issue #7718）**：存在未终结的在途派发事件（pending/queued/dispatched/running）时，`status` 反映该事件状态（`completed`/`cancelled` 保持既有终态）；同时返回 `inflight_event`（含 seq/状态/agent/时间戳）、`last_failed_event`（最近 failed/timeout_failed 事件的 seq/状态/时间戳）、`current_event`/`current_event_seq` 与读数时点 `as_of`。无在途派发时既有状态读数不变。

> 供轮询至终态（completed/cancelled）：调用 `grape issues status --issue_id {issue_id}`（GET 无 body 分支）或 `grape issues detail` 查看。

### PUT /api/issues/{issue_id}/status — 状态迁移

> CLI：grape issues status --issue_id {issue_id} --json '{"status":"processing"}' --json-out（operation_id=issues_status）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| Body | `{"status": "processing"}`（active/processing/awaiting_input/pending_review/completed/cancelled 按流转规则） |
| 出参 | `{"ok": true, "issue_id": ..., "status": "processing"}` |
| 返回 | 200；400 非法迁移；403 无权；404 需求不存在 |

> 流转：active→processing→awaiting_input→pending_review→completed/cancelled；终态不可改。
> **写状态仅限用户本人（JWT / `grape_`）**：`status` 是可被用户高优先级覆盖的「需求中心状态」，若允许 `tk_`
> 会话 token（Agent 执行期）修改，可能与 pipeline 推进的 `stage` 冲突，造成状态不一致、干扰任务执行。

### POST /api/issues/{issue_id}/confirm-done — 确认完成

> CLI：grape issues confirm done --issue_id {issue_id} [--json '{"confirmation":"user_confirmed"}'] --json-out（operation_id=issues_confirm_done）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| Body | `{"confirmation": "user_confirmed"}`（可选） |
| 出参 | `{"ok": true, "issue_id": ..., "status": "completed", "stage": "done"}`；终态幂等 `already_done: true` |
| 返回 | 200；400 已取消；403；404 |

> 任意阶段可确认完成（stage→done）；开发者确认需求完结。

> **Issue #656 人工确认触发条件**：末节点完成且无阻断的 Issue 已由流水线**自动结单**（无需本接口）。
> `confirm done` 仅用于以下显式需人工确认场景：
> 1. issue 处于 `pending_review`（Agent 显式审核点 / 末节点 failed 阻断回退 / Issue 关闭待审核）；
> 2. 用户侧提前收口仍处 active/processing/awaiting_input 的 Issue（如 PR 已合入、卡流转）。
> 幂等：已 completed 再次调用返回 `already_done`，不重复关闭 VCS Issue。

### POST /api/issues/{issue_id}/cancel — 取消

> CLI：grape issues cancel --issue_id {issue_id} --json-out（operation_id=issues_cancel）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | `{"ok": true, "issue_id": ..., "status": "cancelled", "agents_cancelled": n}`；终态幂等 `already_cancelled: true` |
| 返回 | 200；400 已完成不可取消；403 存在但非本人（`无权操作该需求：仅需求本人可取消`）；404 需求不存在 |

> 取消即终止运行中 agent + 停流水线。
> **Issue #5211 口径**：先按全局主键判存（不存在才 404），再判归属（非本人 403），与 `PUT /api/issues/{issue_id}/status` 一致——404 只表示记录不存在，不再把「无权限」掩盖成「不存在」。

### POST /api/issues/{issue_id}/resume — 恢复

> CLI：grape issues resume --issue_id {issue_id} --json-out（operation_id=issues_resume）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | 可恢复状态：`{"ok": true, "issue_id": ..., "status": "processing", "resumed": true}`（回到取消前 stage 继续流转）；已处于 `processing` 时幂等返回 `{"ok": true, "issue_id": ..., "status": "processing", "resumed": false, "dispatch": "skipped"}`，不重复派发 |
| 返回 | 200（可恢复状态 `cancelled`/`failed`/`awaiting_input` 重新进入处理；已处于 `processing` 幂等返回 `resumed=false`）；400 其他状态不可恢复，`detail.message` 携带当前状态；403；404 |

### POST /api/issues/{issue_id}/reactivate — 回迁中转/失败态（Agent）

> CLI：`grape issues reactivate --issue_id {issue_id} --json-out`（operation_id=`issues_reactivate`，Issue #6905）。
> Agent 回迁入口：`awaiting_input` / `pending_review` / `failed → processing`；终态拒绝，重复调用幂等。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅仓库作用域 worker 会话 `tk_`；`tko_`/`grape_`/JWT → 403） |
| Path | `{issue_id}` int（需求卡片 id） |
| 出参 | `{"ok": true, "issue_id": ..., "status": "processing", "changed": true, "reason": ""}`；幂等 `changed=false reason=already_active` |
| 返回 | 200；400 缺少仓库/编号；403 非 worker 会话 token（`tko_`/`grape_`/JWT）/ 仓库作用域不匹配；404 需求不存在；409 ok:false reason=terminal_status（completed/cancelled）/ terminal_delivery_suppressed（PR 已合入且 Issue 已关闭，含 failed 状态，回迁被抑制）/ not_transitionable，detail 回带 current_status、allowed_transitions（由迁移矩阵派生，终态含 reopen/resume 实际落点 `processing`；交付终态抑制时为空）与 reason 对应的 next_action（completed→reopen、cancelled→resume，二者 user_only 需用户/维护者执行；交付终态→无需回迁），无副作用；500 回迁异常（不写状态） |

> 状态迁移复用 `_resume_issue_rows` 单源：`pending_review` 同时把 stage 回落到 owner_agent；
> 真实迁移写一条 `issue_reactivated` 审计事件（from/to/operator）。POST `awaiting-input` 对
> `failed` 返回 409（`awaiting_input`/`pending_review` 为合法来源，返回 200），
> `allowed_transitions=["processing","cancelled","pending_review"]`（迁移矩阵中 failed 的目标态），
> `next_action="grape issues reactivate --issue_id ..."` 指向本端点（会话可执行）。
> `completed`/`cancelled` 终态同样 409：allowed 含矩阵目标与实际落点 `processing`，
> `next_action` 指向 `grape issues reopen`/`grape issues resume`（user_only，需用户/维护者执行）。

### POST /api/issues/{issue_id}/workspace/reset — 重置 Issue 工作区（幂等）

> Issue #4429：运维侧解除「基线换血后 coding 工作区既 ahead 又 behind」的确定性阻断，
> 无需登录 worker 手工清理。幂等：工作区不存在时同样返回成功，可重复调用。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| 鉴权 | 需仓库访问权（真实 repo 成员；API Key 按 managed_repos 复核归属），否则 403 |
| Path | `{issue_id}` int（需求中心 `issue.id`，非 VCS 编号） |
| Body | `{"agent": "coding", "pr_number": ""}`（可选；`agent` ∈ coding/qa/sre，`pr_number` 用于同 Issue 多 PR 隔离） |
| 出参 | `{"status": "ok", "issue": "#N", "agent", "workdir", "existed", "removed", "result", "idempotent": true}` |
| 返回 | 200（`result=absent/removed`）；409 归档守卫拒绝删除（`result=kept_archive_refused`）；500 清理异常（`result=error`）；400 非法 agent；403 无仓库访问权；404 需求不存在 |

> 删除前先由归档守卫保留未推送提交/补丁；拒绝删除时如实返回非 2xx（不会把恢复失败伪装成成功）。
> 每次调用写 `admin_action` 审计事件（action=workspace_reset，含操作者/actor_id/auth_type/issue/workdir/result）。

### POST /api/issues/{issue_id}/workspace/rebuild — 重建 Issue 工作区（幂等）

> Issue #6472：误删后任务内可重入的 workspace 重建入口（目录 + 凭据）。
> 与 reset 相反方向：reset 删除，rebuild 重建。幂等——目录已存在时走 ensure 的复用闸门。
> 人工处置留痕为 `admin_action`（action=workspace_rebuild）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| 鉴权 | 需仓库访问权（真实 repo 成员；API Key 按 managed_repos 复核归属），否则 403 |
| Path | `{issue_id}` int（需求中心 `issue.id`，非 VCS 编号） |
| Body | `{"agent": "coding", "pr_number": "", "task_id": ""}`（可选；`agent` ∈ coding/qa/sre，`task_id` 重建时重挂执行态租约） |
| 出参 | `{"status": "ok", "issue": "#N", "agent", "workdir", "created": bool, "restored": [...], "git_session", "idempotent": bool}` |
| 返回 | 200；403 无仓库访问权；404 需求不存在；409 重建阻断（基线不可用）；500 重建异常 |

> 从共享基线重建 worktree（含 session gitdir 凭据），恢复平台物化资产快照，并在 `task_id` 存在时重挂执行租约。
> 每次调用写 `admin_action` 审计事件（含操作者/actor_id/auth_type/issue/workdir/created/restored）。

### GET /api/issues/{issue_id}/pipeline — 流水线路线图

> CLI：grape issues detail --owner {owner} --repo {repo} --number {number} 更常用；或按 op issues_pipeline_detail（无独立命令，CLI 合并到 detail/pipeline）——查 grape issues -h。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | `{"scene_id", "scene_name", "current_stage", "nodes", "events"}` + Issue #539 可选：`{"issue_stage", "issue_task_status", "review_status", "sre_result"}`（nodes 含 `node_status` 数值码 0-5 + `latest_event`） |
| 返回 | 200；403；404 |

> 节点状态由 `compute_node_statuses` 统一计算（与流水线菜单页一致）；`node_status`：0=pending 1=running 2=completed 3=failed 4=cancelled 5=skipped。
> Issue #539：`review_status` 为需求级业务状态（`pending_review`=待人工确认，节点全 ✓ 仅表示事件执行结束）；`sre_result` = `{task_ref, result_ref}`（SRE 最新任务的引用与脱敏结论摘要，`result_ref.status` 枚举 available/pending/unavailable），供详情页区分「阶段执行完成」与「待人工确认」。

> **轻量视图（Issue #7840）**：可选 query `summary=true`（默认 false）投影 events、nodes 的 `latest_event` 并裁剪 progress 长串（events 保留 `seq`/`event_type`/`status`/`conclusion`/`failure_info.error_code`）；可选 `fields` 为 `events.<field>`/`segments.<field>` 逗号分隔白名单，非法字段返回 400 `INVALID_FIELDS`。

### GET /api/issues/{issue_id}/clarifications — 澄清历史

> CLI：grape issues clarifications --issue_id {issue_id} --json-out（operation_id=issues_clarifications）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| 出参 | `{"messages": [...], "conversation_id": "...", "issue_url": "..."}` |
| 返回 | 200；403；404 |

### POST /api/issues/{issue_id}/clarify — 回复澄清

> CLI：grape issues clarify --issue_id {issue_id} --json '{"message":"..."}' --json-out（operation_id=issues_clarify）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| Body | `{"message": "..."}` |
| 出参 | `{"ok": true, "message": "澄清已发送到 Issue 并同步到任务会话"}` |
| 返回 | 200；400 message 空；403；404 |

> 同步发 GitCode Issue 评论（`💬 开发者澄清` 前缀）+ 写入任务会话；awaiting_input 自动恢复 processing。

### POST /api/issues/{issue_id}/awaiting-input — Agent 声明需求待澄清（澄清三件套·发起）

> 原 `/api/tasks/awaiting-input` 迁移而来（`issue-explicit-awaiting-input-api-design.md`）：awaiting-input 只修改
> **issue 状态**、与任务生命周期正交（单信号），故归属 issues，与 `clarifications`（历史）、`clarify`（用户回复）同组。
> CLI：`grape issues awaiting-input --issue_id {issue_id} --json '{"questions":["问题1","问题2"]}' --json-out`（也接受 `{"questions":"问题1；问题2"}`；operation_id=`issues_awaiting-input`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅 `tk_`；`grape_`/JWT/`BOT_GITCODE_TOKEN` → 403） |
| Path | `{issue_id}` int（需求卡片 id） |
| Body | `{"questions": <string \| string[]>, "reason": "...", "issue_number": 0?}`（questions 接受字符串或字符串数组，数组按换行拼接、去空项；空/全空白返回 400，非字符串元素返回 422，均附格式示例） |
| 出参 | `{"ok": true, "issue_id": 210, "status": "awaiting_input", "changed": true}` |
| 返回 | 200；400 questions 缺失；403 非会话 token / 仓库作用域不匹配 / agent 不在绑定场景节点；404 需求不存在（含语义区分，见下）；409 ok:false reason=terminal_status（completed/cancelled）/ reason=not_transitionable（pending_review 等），detail 回带 current_status、`required_scope`（session_only/user_only）与 `suggestion`（纯命令名+参数），无副作用；500 内部迁移错误（ok:false reason=error，不改状态） |

> **卡片缺行兜底（Issue #667）**：`{issue_id}` 无对应卡片行时，可在 Body 附 `issue_number`
> （GitCode 侧编号，须落在会话 token 的仓库作用域内）——服务端按该编号复用既有卡行；
> 无卡行则经 VCS 核实存在后自动补建（`ensure_issue_task`）再执行状态迁移。404 detail 的 `reason`：
> `issue_not_found`（VCS 侧无此 Issue）/ `internal_card_missing`（卡片 id 与 issue_number 兜底均未命中，
> `hint` 给出 `grape issues detail` 解析指引）。`GRAPE_ISSUE_ID` 注入侧同步修复：事件链路注入时发现
> 卡片行缺失会先补建再注入，消除「同步时序未到 → 空 id」缺口。

> 鉴权：会话 token 的 `(repo_key, agent_type)` 作用域——须与需求的 repo_key 一致且 `agent_type∈{vod,issue}`
> 或属于需求绑定场景节点（Issue #655 / #7539）。效果：`active/processing/failed → awaiting_input` 原子迁移（`changed` 可观测，Issue #7539 放开 failed 澄清出口）、
> 写入澄清问题到会话（`clarifications` 可直接看到）、向本人飞书 bot 发静态卡片（无配置则跳过）；
> 与 `clarify` 回复闭环（awaiting_input → processing）。不终态化、不钉住任务（C 单信号）。
> 409 的 `suggestion` 为纯命令参数，`required_scope` 标明可调用身份：failed/pending_review 为 session_only（tk_ 可执行），completed/cancelled 为 user_only（reopen/resume 需用户/维护者 token，tk_ 不可执行）。


### POST /api/issues/{issue_id}/recover-failed — Agent 重新激活失败需求

> Issue #7539：会话级恢复入口，把 `failed` 需求重新激活为 `processing`（不自动派发）。
> CLI：`grape issues recover-failed --issue_id {issue_id} --json '{"reason":"..."}' --json-out`（operation_id=`issues_recover_failed`）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅 `tk_`；`grape_`/JWT → 403） |
| Path | `{issue_id}` int（需求卡片 id） |
| Body | `{"reason": "..."}`（可选，写入审计事件） |
| 出参 | `{"ok": true, "issue_id": 210, "status": "processing", "changed": true, "reason": ""}`；重复调用 `changed:false` + `reason=already_processing`（或 `already_active`） |
| 返回 | 200；403 非会话 token / 仓库作用域不匹配 / agent 不在绑定场景节点；404 需求不存在；409 ok:false reason=terminal_status（completed/cancelled）/ reason=not_transitionable（pending_review 等），detail 回带 current_status、`required_scope`（session_only/user_only）与可执行 `suggestion`；500 内部迁移错误（ok:false reason=error，不改状态） |

> 鉴权与 `awaiting-input` 同口径：会话 token 的 repo 须匹配需求、`agent_type` 为 vod/issue 或属于需求绑定场景节点。
> 恢复时清空 `stage`/`owner_agent` 与 `completed_*` 字段（与 reopen 同口径，防旧 stage=done 被展示为已完成）；真实迁移写审计事件（`admin_action`，payload 含 `action=reactivate`、`prev_status`、`new_status`、`actor`、`reason`）；重复调用不重复写事件。
> 失败态也可直接调用 `awaiting-input`（`failed → awaiting_input` 合法迁移）；409 `suggestion` 给出带参数的下一条命令。

### POST /api/issues/{issue_id}/pending-review — Agent 提交阶段审核点（等用户双态·待审核）

> 与 `awaiting-input` 对称：`awaiting_input`=「我要你的输入/澄清」，`pending_review`=「我交付这个决策点，请你审核/拍板」。
> **devops 流水线 Agent**（`agent_type` ∈ `DISPATCHABLE_AGENTS`）在
> 仓库作用域、`review:decide` 动作 scope、owner 门禁均通过后，可显式将 issue 置为待审核，不改 stage。
> **owner 门禁**：`issue.owner_agent` 为具体 devops Agent 时，仅该 owner 的会话可置位（`vod` 作为
> 历史哨兵不拦）；非 owner 会话（如 qa 对该节点）调用返回 403 `review_owner_mismatch`（附 `owner`/`suggested_actions`，零写入），需由 Issue
> 流水线把节点 owner 推进后再重试；非 owner 的审查参与方需留证质疑请改用 `grape issues review-points`。
> CLI：`grape issues pending-review --issue_id {issue_id} --json '{"review_points":"...","references":"..."}' --json-out`（operation_id=`issues_pending-review`）。

> **`--issue_id` 接受纯数字内部 id，或 PR 订阅伪 id（Issue #5246，PR-only 场景）**：数字 id 取值来自
> `grape issues detail --json-out` 返回体的 `issue_id` 字段（首选服务端注入的 `$GRAPE_ISSUE_ID`，同源）——
> 它是平台内部需求卡片 id，**不是 GitCode issue number**（`number`）也不是 GitCode 侧 `id`。
> PR-only 任务（PR 无关联 Issue）的 `GRAPE_ISSUE_ID` 形如 `#pr_<pr_num>_<scene_id>`：服务端按会话 token
> 绑定仓库校验该 PR 订阅事件存在后，建/复用最小审核点载体卡片并置位，detail/status/pipeline 均按同一
> `issue.status` 读回。传空/畸形 id（空段、`abc`、畸形 `#pr_`）时服务端在路由入口前置返回
> **400 `{"detail":{"code":400,"message":"invalid issue_id"}}`**（平台统一信封，见本文件「错误返回」与 `README.md`
> 「错误响应统一格式」）；空 id 拼出的 `/api/issues//pending-review` 同口径，不再落 method-mismatch 兜底 405
> （历史症状：`HTTP 405: request failed` 且无 detail，调用方无法自诊断）。
>
> **PR 维度三形态（Issue #3593，仅对 PR 订阅任务 + 同一 PR 放行）**：
> - **PR 票据 id**：`pr_<PR号>_<场景id>`（或 URL 编码的 `#pr_...`），省略场景时取该 PR 最新订阅票据；API/非 CLI 可直接用。
> - **纯数字 PR 号**：CLI（grape 0.3.4 只收纯数字）用 `--issue_id $PR_NUMBER`，服务端按会话任务归属解析，
>   回执 `resolved_as=pr_number`，审核点同样落在 PR 订阅票据卡片上（`pending_review` / `review_status`）。
> - **显式 `body.pr_number`**（API-only）：非 CLI 调用可显式声明 PR 维度，须与路径数字一致，否则 400；
>   `body.scene_id`（API-only）用于多场景订阅同一 PR 时消歧。
> - 派发侧为 PR 订阅任务注入 `GRAPE_PR_TICKET_ID=pr_<PR号>_<场景id>`（非 CLI 可替代 `GRAPE_ISSUE_ID`），
>   不注入 `ISSUE_NUMBER`/`GRAPE_ISSUE_ID`。跨 PR 或真实 Issue 任务使用 PR 维度 → **403**。
> - **无法承载（票据不存在 / 场景不符）→ 404 降级体**：`detail{reason,pr_ticket_ids,fallback}` 并给出官方
>   降级路径——在 PR 评论中记录待人工判断项，并把 PR 链接写入 `references` 字段（与 #10730 降级分支一致）。
>
> **仅 POST**：上面的收敛只作用于本端点（`POST`）；`GET/PUT/DELETE` 对空路径段的行为保持不变，
> 不会返回 `invalid issue_id`。
> 新版 grape CLI 对非数字且非合法伪 id 的 `--issue_id` 已在本地拦截（grape-cli #1634，随 grape-cli 发版生效）；
> worker 启动会核对 CLI 版本，版本线陈旧时提示升级（不阻断启动）。
> **无法唯一映射时的替代入口（Issue #6197）**：伪 id 对应的 PR 在本仓库无订阅事件时，服务端返回
> 404 降级体 `{"detail":{"code":404,"reason":"pr_ticket_not_found","message":"...","pr_ticket_ids":[],"fallback":{...},"hint":"..."}}`
> （Issue #6197 存在性判定在前、Issue #3593 降级契约；`hint` 含 `pr_subscription_not_found` 语义与替代入口），
> `hint` 明确指出改用 PR 评论承载审核结论（`grape git-repo pulls comments create --number <pr_num>`）。
> 调用方按 `hint` 处置，不要把该 404 当作「无说明报错」重试。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **session_only**（仅 `tk_`；`grape_`/JWT → 403） |
| Path | `{issue_id}` string（数字内部 id 或 `#pr_<pr_num>_<scene_id>` 伪 id） |
| Body | `{"review_points": "...", "references": "...(可选，如 PR#/设计文档)", "scene_id": "...(API-only 可选)", "pr_number": 0(API-only 可选)}` |
| 出参 | `{"ok": true, "issue_id": 217, "status": "pending_review", "review_status": "pending_review", "changed": true, "idempotent": false}`（PR 维度另带 `ticket_id`/`pr_number`/`scene_id`/`resolved_as`） |
| 返回 | 200（重复调用幂等，见下）；400 review_points 缺失；403 越权（带 `error_code` + `next_step`，见下）；节点 owner 越权 → 403 detail{error_code:"review_owner_mismatch", owner, agent_type, suggested_actions}（零写入）；404 |

> 鉴权：`agent_type∈DISPATCHABLE_AGENTS` 且 `issue.repo_key == token.repo_key`；
> `issue.owner_agent` 为具体 devops Agent 时仅该 owner 会话可置位（`vod` 哨兵不拦）。效果：
> `active/processing/awaiting_input → pending_review` 原子迁移（`changed` 可观测）、审核点写入任务会话、
> 向本人飞书 bot 发静态卡片「需要你审核确认」（缺配置则跳过）、不改 stage、不终态化（与任务生命周期正交）。
> 用户评论（非 bot）会自动恢复为 processing。
> **403 `error_code` 与 `next_step`（Issue #7056，常见码非穷举）**：
> - `takeover_review_only`：接管 token（`tko_`）不能置位；改用任务会话（`tk_`）。
> - `repo_session_required`：非会话 token；改用 Agent 任务会话。
> - `review_scope_denied`：缺 `review:decide` 动作 scope；改用已登记该 scope 的会话 token。
> - `agent_not_devops`：`agent_type` 不在 devops 白名单；改用流水线 Agent 会话。
> - `repo_scope_missing`：会话 token 未绑定仓库作用域；改用已绑定目标仓库的任务会话。
> - `repo_scope_mismatch`：会话与目标 Issue 不同仓；改用同仓会话（detail 带 `expected_repository`/`actual_repository`）。
> - `takeover_issue_mismatch`：接管 token 绑定的 Issue 与目标不同；对该 Issue 用其自身的接管会话（detail 带 `expected_issue_number`/`actual_issue_number`）。
> - `review_owner_mismatch`：当前节点 owner 是其它 Agent；由 owner 会话调用，或先由 Issue 流水线推进 owner（detail 带 `owner`/`agent_type`/`suggested_actions`/`expected_agent`/`actual_agent`）；非 owner 审查参与方改用 `review-points` 只登记质疑。
> - `pr_review_requires_pr_subscription`：PR 维度审核点仅限 PR 订阅任务会话；改用该 PR 的订阅任务会话，或对真实 Issue 用数字 `issue_id` 调用。
> - `pr_ticket_scope_mismatch`：会话任务属于另一 PR；改用属于目标 PR 的订阅任务会话（detail 带 `pr_number`/`session_pr_number`）。
> **重复调用幂等（Issue #725/#4063/#6361）**：Issue 已处于 `pending_review` 且 `review_points`/`references`
> 与库中快照**等价**（含都为空）时再次调用 → **200 幂等短路**，
> 出参 `{"ok": true, "status": "pending_review", "changed": false, "idempotent": true}`；
> 不重复写会话审核点、不重复发通知。`completed/cancelled` 终态重复调用同样 200 + `idempotent: true`。
> 已处 `pending_review` 但库中快照为空、或本次内容变化时 → **在位刷新**快照并返回 `changed: true`（状态仍为 `pending_review`）。
> CLI/Agent 重复调用处理指引：收到 `idempotent: true` 视为提交已被接受（此前审核点已生效），
> 无需重试、无需换 `issue_id` 兜底；切勿将其当作失败走 405/重试路径。

### POST /api/issues/{issue_id}/review-pass — Agent 判定审核通过

> CLI：`grape issues review-pass --issue_id {issue_id} --json '{"target":"processing|done","evidence":"..."}' --json-out`（operation_id=`issues_review-pass`）。

| 项 | 值 |
|----|-----|
| scope | **session_only**（`tk_` devops agent，或 `tko_` 接管会话 — Issue #4359） |
| Body | `{"target":"processing", "evidence":"用户确认引用"}` |
| 出参 | `{"ok": true, "issue_id": 217, "status": "processing"\|"pending_review", "changed": true\|false, "result": "passed_processing"\|"pending_review"\|"noop", "reason": ""}` |
| 返回 | 200；400（`target=done`，tk_）；403 鉴权/越权；404 |

> 人工闸：`target=done` 一律不可由 agent 落终态——`tk_` 返回 400、`tko_` 返回 403（`reason=agent_finalize_forbidden`），需求完成只走人工 `confirm-done`。
> 仅 `pending_review` 可退出；`target=processing` → 继续流水线；当前 `stage` 已是流水线末节点（`next=done`）时无下游可续 → 归一为 `pending_review`（等人工确认，不写 `completed`）。幂等（重复调用 200 + `changed:false` + `reason:already_target`）。
> **`tko_`（Issue #4359，review_decide）**：仅放行该 token 自己那条**仍 active**的接管会话，且限定**本仓库 + 本 issue**；跨仓/跨 issue/会话已结束 → 403。只承接 pass/reject，`pending-review` 等其余 session-only 端点仍只认 `tk_`。
> **审计（`tk_` 与 `tko_` 两条路径都写）**：每次决策落 `issue_review_decided`（谁/何时/哪个 issue/pass|reject/target/result/changed/auth_type/task_id），`auth_type` 可区分决策来源；审计写失败只告警、不回滚已落地的状态（响应仍按真实变更返回 200）。

### POST /api/issues/{issue_id}/review-reject — Agent 判定审核未通过

> CLI：`grape issues review-reject --issue_id {issue_id} --json '{"target":"processing|awaiting_input","reason":"..."}' --json-out`（operation_id=`issues_review-reject`）。

| 项 | 值 |
|----|-----|
| scope | **session_only**（`tk_` devops agent，或 `tko_` 接管会话 — Issue #4359） |
| Body | `{"target":"processing"\|"awaiting_input", "reason":"打回原因"}` |
| 出参 | `{"ok": true, "issue_id": 217, "status": "processing"\|"awaiting_input", "changed": true\|false, "result": "rejected_processing"\|"rejected_awaiting_input"\|"noop"}` |
| 返回 | 200；403 鉴权/越权；404 |

> 仅 `pending_review` 可退出；默认 `processing`（打回继续改）；`awaiting_input`（转澄清）。幂等。
> `tko_` 的授权范围与 `review-pass` 相同（仅本仓+本 issue、仅自己那条 active 接管会话、仅 pass/reject）；每次决策（`tk_` 与 `tko_`）都写审计 `issue_review_decided`，写失败只告警不回滚状态。

### POST /api/issues/{issue_id}/attachments — 上传附件

> CLI：grape issues upload attachment --issue_id {issue_id} --file {path} --json-out（operation_id=issues_upload_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int |
| Body | `multipart/form-data`，字段 `file` |
| 出参 | `{"url": "...", "filename": "...", "size": N}` |
| 返回 | 200；400 类型/大小超限；403；404 |

### GET /api/issues/{issue_id}/attachments — 列出附件

> CLI：grape issues delete attachment 同组；列出附件无独立命令（API/前端使用），或经 detail 富化字段。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（三通道） |
| Path | `{issue_id}` int |
| 出参 | `{"attachments": [{"filename", "url", "size", ...}]}` |
| 返回 | 200；403；404 |

### DELETE /api/issues/{issue_id}/attachments/{filename} — 删除附件

> CLI：grape issues delete attachment --issue_id {issue_id} --filename {filename} --json-out（operation_id=issues_delete_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{issue_id}` int、`{filename}`（UUID 名） |
| 出参 | `{"ok": true, "message": "已删除"}` |
| 返回 | 200；400 非法文件名；404 附件/需求不存在；403 |

### POST /api/issues/attachments/pre-upload — 建单前临时附件上传

> CLI：`grape pre upload attachment --repo_key {repo_key} --file {path} --json-out`（operation_id=pre_upload_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Query | `repo_key`（必填，目标仓库） |
| Body | `multipart/form-data`，字段 `file` |
| 出参 | `{"url": "...", "filename": "...", "safe_name": "...", "size": N}` |
| 返回 | 200；400 repo_key 缺失/类型或大小超限；401；403 非本仓成员 |

> 写面归属校验：`require_repo_access` 校验调用方对该仓库有访问权；成功后落 `issue_attachment_pre_uploaded` 审计（repo_key/safe_name/size）。返回的 `safe_name` 在创建 Issue 时精确关联。

### DELETE /api/issues/attachments/pre-upload/{filename} — 删除建单前临时附件

> CLI：`grape pre delete attachment --repo_key {repo_key} --filename {filename} --json-out`（operation_id=pre_delete_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **user_only**（`grape_`/JWT；`tk_` → 403） |
| Path | `{filename}`（32 位十六进制 UUID 文件名 + 扩展名） |
| Query | `repo_key`（必填，目标仓库） |
| 出参 | `{"ok": true, "message": "已删除"}` |
| 返回 | 200；400 非法文件名/repo_key 缺失；401；403 非本仓成员；404 附件不存在 |

> 写面归属校验与审计同 pre-upload（落 `issue_attachment_pre_deleted`，detail 含 repo_key/filename）。

### GET /api/issues/{owner}/{repo}/comment-attachments/proxy — 评论附件只读代理

> CLI：`grape proxy comment attachment --owner {owner} --repo {repo} --url {url} --exp {exp} --sig {sig} --json-out`（operation_id=proxy_comment_attachment）。

| 项 | 值 |
|----|-----|
| scope（x-token-scope） | **dual**（JWT/`grape_`；有效签名地址免登录） |
| Path | `{owner}`、`{repo}` |
| Query | `url`（必填，`https://gitcode.com/user-attachments/` 白名单前缀）、`exp`、`sig`（短 TTL 签名） |
| 出参 | 二进制流（`application/octet-stream`，`Content-Disposition: attachment`，`X-Content-Type-Options: nosniff`，`Cache-Control: no-store`） |
| 返回 | 200；400 非法附件地址；401 无签名且未认证；403 无仓库权限；502 代理凭据或上游失败 |

> 访问控制：短 TTL 签名（Agent 只读临时地址）**或** 已认证用户 + 该仓库访问权限；响应头强制附件下载，杜绝跨仓 IDOR 与平台域 XSS。

---

## 错误返回（全端点通用）

> 格式与全量状态码契约见 `README.md`「错误响应统一格式」；`detail.message` 英文。

| 码 | message（英文） | 场景 |
|----|--------------|------|
| 400 | Bad Request / Invalid parameter | 创建时仓库/标题/描述缺失等参数错误 |
| 401 | Unauthorized | 未认证 / token 失效 |
| 403 | Forbidden | 无权限（含 session token 不适用于账户类端点） |
| 404 | Not Found | Issue #N 不存在 |
| 409 | Conflict | 创建时同标题 Issue 已存在 |
| 502 | Bad Gateway | GitCode 创建 Issue 失败 |

```json
{"detail": {"code": 404, "message": "Not Found"}}
```
---

## GET /api/issues/{owner}/{repo}/pr/{pr_number}/diagnosis — PR 失败诊断（只读）

> scope（x-token-scope）：**read**（JWT / `tk_` 会话 token / `grape_` API Key）。
> Issue #6789：进入「介入解决」时先只读诊断该 PR 订阅失败的事实，不产生任何写入。

`pr_number` 为 PR 订阅伪卡片对应的真实 PR 编号；可选查询参数 `scene_id` 用于多场景消歧
（同一 PR 有多场景事件时，选中该场景的失败轮次作为诊断对象），`event_seq` 指定具体失败轮次
（优先于 `scene_id`，与 `failure_events[].seq` 对应；不传则取最新失败轮次），`intervention_issue`
指定待补关联的介入单号（只读校验归属/办结并带出其最近结论与证据）。

出参：`facts`（PR 状态、失败版本/当前版本及是否变化、失败轮次、原事件 seq、场景、任务是否实际启动、
可读失败原因、是否已有补验/处置/介入单及其结论证据、未处置失败 seq 列表）、`unknown`（无法核实项，
只含实际缺失的项）、`summary`（结构化诊断摘要对象：`code/pr_status/task_started/failure_rounds/has_undisposed`，
前端通过 `pr_intervention.summary_*` i18n 键渲染显示文本）、
`suggestions`（动作清单：`action/target/scene_id/creates_issue/dispatches/blocked/blocked_reason`，
`action` 为稳定 code——前端通过 `pr_intervention.action_<code>` i18n 键渲染标签，服务端不发本地化文本）、
`failure_events`（各失败轮次 seq/状态/原因/是否已处置）、`linked_intervention`（传入 `intervention_issue`
时返回该单 `issue_number/status/conclusion/evidence`，校验不通过时为 `error`）、`evidence`。
仅查看/退出不新建需求、不派工。
PR 状态不可核实时不默认下派补验/排查；仅当 PR 仍开放且失败后无新提交（失败版本与当前 PR 版本一致）
时才允许重试，已合入/已关闭/版本变化/状态不可核实均阻断对过期版本重派。

---

## POST /api/issues/{owner}/{repo}/pr/{pr_number}/disposition — 登记 PR 失败处置（幂等）

> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）。
> Issue #6789：负责人对**选定失败事件**登记处置，不重写 `events.status`（原任务仍为 failed）。

请求体：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `event_seq` | int | ✅ | 被处置的失败事件 seq |
| `action` | string | 否 | 处置动作，当前为 `mark_disposed` |
| `reason` | string | ✅ | 处置原因 |
| `evidence` | string | 否 | 证据链接/补验依据 |
| `scene_id` | string | 否 | 失败事件所属场景（缺省按事件推导） |
| `intervention_issue` | string | 否 | 补关联已办结但未自动关联的介入单号（须属于本 PR 且已办结，否则 400 拒绝） |

幂等键 `(repo, pr_number, event_seq, actor)`：重复确认不重复落库。补关联只补写空票据：
该事件已有自动关联的介入单时保留原单号、不覆盖追溯。当该 PR 无其他未处置失败时，
卡片以独立的「已处置」态移出「失败待处置」，计数同步；原任务仍为 failed，不补记 QA 通过。
历史仍可查原失败记录。无仓库权限的用户返回 403；写入失败返回 500 且保留待办。

---

## GET /api/issues/{owner}/{repo}/loop-stats — 仓库场景 Loop 统计（只读聚合）

> scope（x-token-scope）：**read**（JWT / `tk_` 会话 token / API Key，受仓库读权限与会话仓库作用域约束）。
> operation_id：`issues_loop_stats`（Issue #7924）。

一次只读聚合返回仓库内真实 Issue 按场景汇总的统计，替代 `per_page=0` 全量拉取：

```json
{
  "scene-id-a": {"total": 120, "closed": 84, "rate": 70},
  "scene-id-b": {"total": 8, "closed": 1, "rate": 13}
}
```

| 项 | 值 |
|----|-----|
| Path | `{owner}` / `{repo}` |
| 出参 | `{<scene_id>: {"total", "closed", "rate"}}`；`rate` 为四舍五入（half-up）的完成百分比整数 |
| 统计口径 | 仅真实 Issue；排除 PR 订阅载体行、合成卡与已确认删除卡；无场景行回落到仓库默认场景；`closed` 指 `status=completed` |
| 返回 | 200；401；403（无仓库读权限/跨会话仓库）；503 `LOOP_STATS_UNAVAILABLE`（聚合暂不可用，可重试） |

示例：`curl -H "Authorization: Bearer $TOKEN" https://<host>/api/issues/{owner}/{repo}/loop-stats`

HTTP 契约与 `GET /api/issues/{owner}/{repo}?per_page=100&page=1`、`status/statuses` 过滤共用同一仓库读守卫。
