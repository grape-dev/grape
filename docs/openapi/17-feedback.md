# Feedback 意见反馈接口（/api/feedback）

> This doc contains no real IP, domain, password, account or token.

> 对外公开（feedback-openapi-expose-design.md weekly-08 收录）。
> 认证分级：
> - `POST /api/feedback` Submit：**dual**（`grape_` API Key / Web JWT / `tk_` 会话 token 均可）
> - `mine` / `context` / `delete` / `upload`：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> - `list` / `stats` / `status`：**admin-only**（JWT role=admin），**不进公开契约**。

> **CLI 命令**：由契约 `operation_id` 派生（`<tag> <verb>`，issue-45-cli-design.md §3.1）。

| operation_id | CLI 命令 |
|---|---|
| `feedback_submit` | `grape feedback submit` |
| `feedback_mine` | `grape feedback mine` |
| `feedback_context` | `grape feedback context <event_seq>` |
| `feedback_delete` | `grape feedback delete <fid>` |
| `feedback_upload` | `grape feedback upload` |

## POST /api/feedback — 提交反馈
> scope（x-token-scope）：**dual**（JWT / API Key / `tk_` Agent 会话均可用）
> CLI：`grape feedback submit --json '{...}'`

请求头：`Content-Type: application/json`

请求体（FeedbackBody）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `category` | string | 必填：bug / suggestion / question / other |
| `title` | string | 必填：标题 |
| `description` | string | 必填：描述 |
| `page_url` | string | 否：来源页面 URL |
| `repo_key` | string | 否：仓库（JWT/API Key 且无 event_seq 时生效；声音类反馈必填并作为落库与建单目标仓，含 `tk_` 会话） |
| `attachment_url` / `attachment_name` | string | 否：附件（配合 `/upload`） |
| `event_seq` | int | 否：失败事件 seq（服务端现查任务上下文落库） |
| `feedback_kind` | string | 否：Agent 元类别（cli_ux / skill_quality / token_waste / other） |
| `app_id` | string | 否：应用标识（`grape-dsh` / `grape-kit` / `grape-cli`），非法值 400；平台**不**据此推导仓库 |
| `origin` | string | 否：声音来源（`manual_form` / `conversation` / `client_telemetry`），非法值 400；非空即声音类反馈，必须有显式非空 `repo_key`（缺失/空白 400） |
| `kind` | string | 否：声音类别（`complaint` / `wish` / `error_report`），映射 `complaint`→`other`、`wish`→`suggestion`、`error_report`→`bug`；原始值落库并在 `mine`/`list` 回传；非法值 400 |
| `client_channel` | string | 否：反馈渠道（`dsh` / `aishell`）；非法值置空不报错 |
| `plugin_version` | string | 否：插件版本（≤64 字符，超长截断）；空时回退 `client_version`；字面量 `unknown`/`other` 归一为空串（避让哨兵/聚合桶），`\r`/`\n` 替换为空格 |
| `client_os` | string | 否：系统（`windows` / `macos` / `linux`；兼容 `win32`→`windows`、`darwin`→`macos`） |
| `client_version` | string | 否：旧字段别名，仅在 `plugin_version` 为空时生效 |

客户端上下文（`client_channel` / `plugin_version` / `client_os`）归一规则：
- 仅 `source='user'` 写入；Agent（`tk_`）提交三列恒空串；
- 枚举白名单外的值**置空并记 warn**，请求仍返回 **200**（老包/灰度包不因枚举漂移提交失败）；
- 存量反馈不回溯，三列为空串（管理端归入「未知」桶，可筛 `unknown`）；
- `plugin_version` 的字面量 `unknown`/`other` 也归一为空串：前者是管理端未知桶哨兵、
  后者是 Top-N 余量聚合桶，同值会撞桶（后写覆盖先写、筛选筛不到字面量那条）。
- `plugin_version` 的 `\r`/`\n` 等控制字符替换为空格，避免客户端伪造服务端日志行。

Agent（`tk_`）提交说明：
- 服务端从 token **权威解析**任务/agent/技能，忽略 body 的 `event_seq`；普通 Agent 反馈忽略 body 的 `repo_key`，声音类反馈例外——必须显式传非空 `repo_key`，并以其作为落库与建单目标仓（`tk_` 会话同样生效）；
- 落库 `source='agent'`；普通 Agent 反馈每任务（session_key）最多 2 条，超出返回 **429**；声音类反馈（origin 为 `manual_form`/`conversation`/`client_telemetry`）不受该上限拦截，也不占用该计数；
- 反馈随后由后台 reconcile worker 按技能归属自动转 Issue（见「反馈 → Issue 闭环」）。

声音类反馈（`origin` ∈ `manual_form` / `conversation` / `client_telemetry`）统一走 `POST /api/feedback`：
- `title`=摘要，`description`=用户原话/声音正文；仅保存这两项，不存整段对话；
- 必须显式传非空 `repo_key`，为空或缺失返回 **400**；平台不按 `app_id` 推导/补全仓库；
- `source` 仍由认证自动计算（`user`/`agent`）；`app_id` / `origin` 原样入库并在 `mine`/`list`/`stats` 可筛可回传；
- 落库前对 `title`/`description` 做服务端脱敏（凭据、邮箱、手机号、证件/卡号、IP、路径等替换为脱敏占位），敏感不拒收；
- 所有声音类反馈统一由 `feedback_issue_converter` 按 `repo_key` 建 issue（不传 `scene_id`，不因 `source=agent`/`skill_scope=official`/`feedback_kind=cli|platform` 被分流到官方技能仓）；
- 撤回/删除复用 `DELETE /api/feedback/{fid}`：仅删平台留存数据；未建单的不再转 issue，已建单的 issue 保留不自动关，并回传 `status: "withdrawn"`、`converted`、`issue_retained`、`issue_url`/`issue_number`；
- 30 天 TTL 仅清理声音类 `user_feedback` 行，不触碰已建 issue、Agent 反馈与普通反馈；
- `/api/track/voice` 声音接入已下线：保留兼容路由返回 **410** `VOICE_INGEST_RETIRED`，不再写入或建单，客户端请改走 `POST /api/feedback`。

```bash
# 用户提交（API Key 三通道自动带 Authorization）
grape feedback submit --json '{"category":"bug","title":"x","description":"y"}'
# Agent 自动反馈（tk_ 经 GRAPE_SESSION_TOKEN 注入 → token 权威解析仓库/任务/技能）
grape feedback submit --json '{"category":"suggestion","title":"CLI 不友好","description":"...","feedback_kind":"cli_ux"}'
```

> 必填 `category` / `title` / `description`；可选 `feedback_kind` / `page_url` /
> `event_seq` / `repo_key` / `attachment_name` / `attachment_url`。

| 出参 | `{id, status: "open", message, app_id, origin, kind}` |
| 返回 | 200；401 未认证；429 超限 |

## GET /api/feedback/mine — 我的反馈列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape feedback mine [--page 1] [--size 10]`

| Query | `page`（**1-based，默认 1，合法范围 `1..total_pages`**；`page=0` → 422，越界 page 返回空列表）`size`（默认 10，≤100）`app_id`（应用过滤）`origin`（声音来源过滤） |
| 出参 | `{items:[{id,category,title,description,attachment_url,attachment_name,status,priority,handler_name,handler_remark,created_at,updated_at,source,skill_name,issue_url,issue_number,issue_id,repo_key,issue_stage,issue_status,issue_node,issue_terminal,needs_verification,client_channel,plugin_version,client_os,app_id,origin,kind}], total, page, total_pages}`（`page` 回显请求页，1-based；`total_pages` 为页数，即合法页范围 `1..total_pages`；Issue #5216：`issue_stage/issue_status` 为关联 Issue 实时状态，`needs_verification=true` 表示 resolved 但关联 Issue 未终态，前端展示「待验证」） |
| 返回 | 200；401 未认证 |

## GET /api/feedback/context/{event_seq} — 反馈上下文
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape feedback context 12345`

| Path | `{event_seq}` |
| 出参 | `{event_seq, repo_key, issue_id, issue_number, agent_type, event_status, task, engine, skill, fail_summary}` |
| 返回 | 200；404 事件未找到或无权限 |

## DELETE /api/feedback/{fid} — 删除反馈
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape feedback delete <fid>`

| Path | `{fid}` |
| 出参 | 普通反馈 `{success, message}`；声音类反馈 `{success, message, status: "withdrawn", withdrawn, deleted, converted, issue_created, issue_kept, issue_retained, issue_closed: false, issue_url, issue_number}`（已建单保留 issue，不自动关闭） |
| 返回 | 200；403 非本人；404 不存在 |

## POST /api/feedback/upload — 上传附件
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape feedback upload --file <path>`（multipart）

| Body | multipart `file`（jpg/png/webp/gif/zip，≤5MB，扩展名/Content-Type/文件头魔数三重校验） |
| 出参 | `{url, file_key, is_zip, original_name}` |
| 返回 | 200；400 类型/大小不支持；401 未认证 |

## 管理端点（admin-only，不进公开契约）

| 端点 | 说明 |
|------|------|
| `GET /api/feedback/list?status=&category=&search=&source=user|agent&app_id=&origin=&channel=&os=&plugin_version=&page=&size=` | 管理列表（含 source/app_id/origin 筛选、skill/issue 列、客户端上下文三过滤；出参回传 `client_channel`/`plugin_version`/`client_os`/`app_id`/`origin`/`kind`/`issue_node`）；分页 **0-based**（`page` 默认 0，合法范围 `0..ceil(total/size)-1`），与本文件其余 1-based 列表不同，迁移管理台时注意 |
| `PUT /api/feedback/{fid}/status` | 状态流转（handler_name 取 admin token username）；Issue #5216：置 `resolved` 时校验关联 Issue 终态，非终态返回 **409** `{detail:{code,message,issue_stage,issue_status,needs_confirmation:true}}`，请求体带 `confirm=true` 二次确认后放行；admin 手工 resolved/closed 不被自动对账覆盖；Issue #7527：技能类反馈置 `resolved` 前必须有关联 Issue（`issue_url` 非空），仅凭 `handler_remark` 直接 resolved 返回 `{success:false,code:"ISSUE_LINK_REQUIRED"}`；请求可带 `issue_url`，或 `issue_number` + `issue_repo_key`（缺省行 `repo_key`）挂接既有单，同条 UPDATE 写入同源 `issue_url`/`issue_number`；`issue_url` 尾号与 `issue_number` 不一致返回 `ISSUE_LINK_MISMATCH` |
| `POST /api/feedback/link-issue` | Issue #7527 批量挂接：Body `{feedback_ids:[...], issue_url}` 或 `{feedback_ids:[...], issue_number, issue_repo_key}`；每条反馈在同一 UPDATE 写入同源 `issue_url`/`issue_number`（URL 尾号必须与单号一致），返回 `{success,updated,issue_url,issue_number,items}` |
| `GET /api/feedback/stats?app_id=&origin=` | 统计（byStatus / byCategory / bySource / byChannel / byOs / byPluginVersion / byAppId / byOrigin；`app_id`/`origin` 过滤收窄全部桶） |

客户端上下文三过滤口径（Issue #4588）：
- `channel`：`dsh` / `aishell`，另支持 `unknown` 哨兵（= 空串桶）；白名单外的筛选值按字面匹配（无命中即空列表）。
- `os`：`windows` / `macos` / `linux`，兼容别名 `win32`→`windows`、`darwin`→`macos`，另支持 `unknown` 哨兵。
- `plugin_version`：精确匹配；`unknown` 哨兵 = 空串桶。写入侧把字面量 `unknown`/`other` 也归一为空串，
  避免与哨兵桶/聚合桶撞桶（`plugin_version=unknown` 永远只指向「未知」桶）。
- 三过滤可任意组合（含与 `status`/`source` 组合），全部参数化，无拼接注入面。

`stats` 的客户端上下文三分组口径（Issue #4588）：
- `byChannel` / `byOs`：全量分组（写入侧有白名单，基数 ≤ 4：三个枚举值 + `unknown`）。
- `byPluginVersion`：**按 Top-N（20）截断**，其余归入 `other` 桶 —— 版本号是客户端自由文本，
  去重基数无界，不截断会让 stats 随版本串无界增长；`other` 是聚合桶、不是真实版本号，调用方不可下钻。
  **20 是需求侧定稿的桶数上限**（Issue #4588 需求补充，2026-11-30 决策）：一次 stats 响应的
  `byPluginVersion` 最多 20 个桶（含 `other`），调用方按此解析即可；该数字与列表接口分页
  默认值 `size=20` 无关（代码刻意不复用同一常量，改分页默认值不影响本统计口径），
  也不依赖任何管理台页面。
- 空串一律归 `unknown` 桶（与筛选哨兵同一口径），各桶计数之和等于未删除反馈总数。

## 反馈 → Issue 闭环（Agent 自动反馈）

- `tk_` Agent 提交落 `source='agent'` 后，后台 reconcile worker 周期扫描未转换行；
- 路由：`skill.scope='official'` → 官方技能仓库（`GRAPE_SKILLS_REPO` 配置，全局 bot 身份）；
  `repo`/`user` → 反馈所属仓库（仓库 bot token 身份）；声音类反馈（origin ∈ 三类声音来源）**强制走 `repo_key`**，不因 `source=agent` / `skill_scope=official` / `feedback_kind=cli|platform` 分流到官方技能仓；
- 幂等：同 `(task_id, skill_name, title)` 只建一个 Issue，组内全部回写；声音类正文模板包含 `app_id`、`origin`、标题与内容，且正文/标题落 issue 前再次脱敏；
- 成功回写 `issue_url`/`issue_number`/`converted_at`（二者同源，URL 尾号与单号一致）；失败/仓库不可达/配置缺失 → 下轮重试，admin 列表可见。
- 历史批量单（来源仓 `repo_key` 与批量单目标仓不同，如反馈 46005/46013/46016 → `grape-dev/grape#7515`）不回填时按显式映射回填：
  `python3 scripts/backfill_feedback_issue_url.py --issue-repo 7515=gitcode:grape-dev/grape`（dry-run 输出审计清单）加 `--apply` 落库并生成备份、可 `--rollback <backup>`；
  未提供映射的历史行不猜测目标仓，保留在 unmapped 清单待人工确认。
