# Repos 仓库接口（/api/repos）

> 对外公开（部分只读），认证：`get_current_user_or_api_key`。
> scope（x-token-scope）：平台业务接口（managed/member/sync/check-name/create/host/repair/bot-token/deploy-url/remove/project-info 等）= **user_only**；
> `{owner}/{repo}/git-credential`、`{owner}/{repo}/workspace`（CLI 私有） = **session_only**（仅 `tk_`）。
> ⚠️ **与 `/api/git-repo` 区分**：本接口（`/api/repos`）是 **grape 平台的仓库接口**，承载 grape 平台业务属性
> （托管/同步/成员/bot token/部署 URL/项目知识等）；而 `/api/git-repo`（见 10-git-repos.md）是
> **Git 仓库透传接口**（Issue/PR/内容/分支等由 gitcode/github/gitlab 提供，后端由 token 的 repo_key 前缀判定）。

## GET /api/repos/managed — 托管仓库列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `status`（可选）等 |
| 出参 | `[{repo_key, repo_owner, repo_name, full_name, webhook_id, bot_username, dev_scene, host_status, is_hosted, credential_missing, credential_missing_fields, credential_complete, deploy_url, created_at}]` |
| 返回 | 200 |

**`is_hosted` 语义（保持既有对外口径）**：表示「三项凭据齐备」（webhook + 验签密钥 +
推送凭据），与 `credential_complete` 同值——原先按 `is_hosted=true` 推断「可推送」的
第三方调用方不受影响。托管存在性不要读它，读 `in_managed`（托管表里有没有这一行）；
缺哪几项读 `credential_missing_fields`（`webhook` / `webhook_secret` / `push_credential`）。

---

## GET /api/repos/member — 成员仓库列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| 出参 | 用户参与的仓库数组 |
| 返回 | 200 |

**三态字段口径（Issue #7037，读前必看）**

| 字段 | 含义 | 消费口径 |
|---|---|---|
| `in_managed` | 托管表里有没有这一行（是否托管过） | **列表主结论用它**：`false` 才是「未托管」 |
| `is_hosted` | 三个要件（webhook + 验签密钥 + 推送凭据）是否齐备；与 `credential_complete` 同值 | 只用于凭据结论，不代表「有没有托管」 |
| `credential_complete` | 同上；实现恒为布尔（判定不可用时按「不齐备」处理，不会出现 `null`） | 缺项判定 |
| `missing` / `credential_missing_fields` | 缺哪几项（`webhook` / `webhook_secret` / `push_credential`） | 设置页缺项清单；`missing` 全量，`credential_missing_fields` 仅在 webhook 已建时下发（兼容字段，口径未变） |
| `credential_missing` | 「webhook 已建但凭据不全」的布尔（兼容字段，口径未变；webhook 未建时为 `false`） | 存量调用方沿用；判「有没有缺项」请读 `missing` |

> `host_status` 的终态（`admin_required` / `repo_moved` / `repo_deleted` / `credential_denied`）
> **优先于** `credential_missing` 展示：这些结论的下一步动作各不相同，不会被压平成
> 「凭据未补全」。
>
> `host_status` 也**不再透出历史流程残留**：凭据事实齐备（`credential_complete=true`）时，
> 早年写下的 `webhook_pending` / `partial` / `webhook_missing` / `bot_missing` 一律按「完整」
> 下发（空串）。否则同一行会出现列表卡亮「!（半截托管）」而工作台说「Webhook 正常」的
> 自相矛盾。真缺项的行由 `missing` 表达，信号不丢；缺项时的 `webhook_missing` / `bot_missing`
> 仍原样保留（它们说得清缺什么），说不清的流程标记收成 `credential_missing`。
>
> `webhook_stale` / `webhook_mismatch`（地址漂移 / 验签密钥不一致）下一步是**重建 webhook**，
> 不是补凭据，因此齐备与否都原样下发。取值域与投影口径的单一来源见
> `src/domains/mgmt/user/host_status.py`：列表、托管列表、设置页、补绑出参共用一份。

> ⚠️ 不要把 `is_hosted=false` 当成「未托管」渲染：webhook 丢失/凭据失效时它同样是 false，但仓库仍在托管表中。用 `is_hosted` 当主结论会把「待修复」显示成「被解绑」。

---

## POST /api/repos/sync — 同步仓库
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| 出参 | `{"ok": true, ...}` |
| 返回 | 200 |

---

## GET /api/repos/check-name — 校验仓库名
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `name` / `owner` 等 |
| 出参 | `{"available": bool, ...}` |
| 返回 | 200 |

---

## POST /api/repos/create — 创建仓库
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（CreateRepoBody）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `name` | string | ✅ | 仓库名 |
| `description` | string | 否 | 描述 |
| `private` | bool | 否 | 私密 |
| `visibility` | string | 否 | 可见性 |
| `auto_init` | bool | 否 | 自动初始化（默认 true） |
| `default_branch` | string | 否 | 默认分支（main） |
| `org` | string | 否 | 组织 |
| `host_after_create` | bool | 否 | 创建后是否托管 |

出参：`{repo, full_name, owner, name, provider, hosted, host_status, error_code, step, host_warning, host_error, retry_count, retryable, webhook_id, webhook_verified, web_url, message}`

返回（Issue #8357 自动托管）：200。默认 `host_after_create=true` 建仓后自动托管：`hosted=true` 表示托管完成；托管失败仍返回 200（仓库已创建），但 `hosted=false` 且结构化给出 `host_status` / `error_code` / `step` / `host_warning`（并落库 `managed_repos`）：`WEBHOOK_URL_NOT_CONFIGURED`（`step=configure_webhook_url`）、`TOKEN_NOT_BOUND`（缺平台凭据）、`PERMISSION_DENIED`、`RATE_LIMITED`（`retryable=true`）、`REPO_NOT_FOUND`、`UPSTREAM_UNAVAILABLE`、`WEBHOOK_MISMATCH`、`HOST_FAILED`。显式 `host_after_create=false` 只建仓（`hosted=false`，无 `error_code`）。

返回：400 `TOKEN_NOT_BOUND`（缺该平台个人 Token/API Key，`missing=["token"]`、`step=resolve_token`）；上游建仓失败按既有错误体返回。

---

## POST /api/repos/host — 托管仓库
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（RepoAction）：`{"full_name": "owner/repo"}`

| 出参 | `{"full_name", "webhook_id", "host_warning", "message"}` |
| 返回 | 200 = 成功（`host_warning` 仅表示成功但有告警）；**托管失败不再以 2xx 返回**（Issue #7632）：403 权限/凭据 / 409 `webhook_mismatch` / 429 限流 / 502 其它上游失败，失败体在 `detail`，字段同 `{status, host_status, step, missing, message, code, error_code}` |
| 返回（无主仓认领被拒） | 403 `REPO_CLAIM_FORBIDDEN`：托管人为空时，只有平台管理员、该仓已登记组织的 owner/admin、或该仓上游**仓库管理员/组织所有者**（admin/owner）可以托管 |
| 返回（认领探测未完成，Issue #8187） | **429** `REPO_CLAIM_PROBE_RATE_LIMITED`（上游限流）或 **503** `REPO_CLAIM_PROBE_UNAVAILABLE`（上游不可达/无法判定），`detail={code, error_code, message, retryable:true, reason, repo_key}`；「探测未完成 ≠ 权限不足」，文案提示稍后重试 |
| 返回（限流，Issue #6160） | **429**，`detail={code:429, error_code:"RATE_LIMITED", retryable:true, retry_after:<秒，默认取上游 Retry-After 原值>, message, host_status, step}`，响应头带 `Retry-After`；文案「操作过于频繁，请 N 分钟后重试」|

---

## PUT /api/repos/{owner}/{repo_name}/host-user — 补绑托管人（Issue #6425）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `provider` / `repo_key`（可选；同名仓跨平台精确匹配） |
| Body | `{"host_user_id": "<目标用户 id>"}`（省略 = 当前登录账号） |
| 出参 | `{repo_key, host_user_id, is_hosted, credential_complete, missing, host_status}` |
| 返回 | 200；未托管 404 `REPO_NOT_FOUND`；目标账号无该平台凭据 400 `TOKEN_NOT_BOUND`；普通成员指定他人 403 `PERMISSION_DENIED` |

半截托管（webhook 已建、缺推送凭据）的补绑入口：写前用**目标账号身份**校验该平台
用户凭据可用（PAT 或 OAuth），写后重算完整性状态。普通成员只能绑定自己，管理员可指定他人。
`is_hosted` = 补齐后是否三项齐备（与 `credential_complete` 同值）；托管存在性本接口
恒成立（能补绑即存在托管行）。

---

## POST /api/repos/{owner}/{repo}/host-request — 申请托管人处理（Issue #7037）

| Query | `provider` / `repo_key`（可选；同名仓跨平台精确匹配） |
| Body | `{"message": "<可选说明>"}` |
| 出参 | `{status, repo_key, host_user_id, host_user_login, message}` |
| 返回 | 200；未托管 404 `REPO_NOT_FOUND`；调用方不可见该仓 403 `NOT_REPO_VISIBLE`；无托管人 409 `REPO_NO_HOST`（「该仓库尚未指定托管人，需平台管理员或仓库管理员先完成托管」）；申请自己 400 `ALREADY_REPO_HOST` |

可见性口径与「能否打开该仓库」一致（`user_repos` 行存在即视为有权，Issue #6915）。
通知走既有仓库 IM 通道并写审计行，不新建数据表。

---

## 仓库接入的写动作（Issue #7037）—— 控制台入口，CLI 侧在 worker 模式隐藏

| 端点 | 作用 | 返回 |
|---|---|---|
| `POST /api/repos/{owner}/{repo}/webhook/rebuild` | 用平台候选令牌链重建 webhook 并生成验签密钥 | 200 `{repo_key, webhook_id, is_hosted, credential_complete, missing, host_status}`；400 `REPO_KEY_INVALID` / `WEBHOOK_SECRET_NOT_APPLICABLE` / `WEBHOOK_URL_NOT_CONFIGURED` / `TOKEN_NOT_BOUND`；403 `REPO_ADMIN_REQUIRED` / `REPO_CREDENTIAL_REJECTED` / `REPO_CLAIM_FORBIDDEN` / `REPO_HOSTED_BY_OTHER` / `REPO_UNOWNED_REQUIRES_CLAIM` / `REPO_OWNERSHIP_CHECK_UNAVAILABLE`；404 `REPO_NOT_FOUND`；409 `REPO_MOVED` / `REPO_DELETED`；502 `WEBHOOK_ACTION_FAILED`；429 `REPO_CLAIM_PROBE_RATE_LIMITED`；503 `REPO_CLAIM_PROBE_UNAVAILABLE` |
| `POST /api/repos/{owner}/{repo}/webhook/secret` | 历史端点（设置页实际调 `webhook/rebuild`，仍走旧归属守卫） | 400 `REPO_KEY_INVALID` / `WEBHOOK_SECRET_NOT_APPLICABLE` / `WEBHOOK_URL_NOT_CONFIGURED`；403 `REPO_ADMIN_REQUIRED` / `NOT_REPO_OWNER` / `REPO_CREDENTIAL_REJECTED` / `REPO_CLAIM_FORBIDDEN`；404 `REPO_NOT_FOUND`；409 `REPO_MOVED` / `REPO_DELETED`；502 `WEBHOOK_ACTION_FAILED`；429 `REPO_CLAIM_PROBE_RATE_LIMITED`；503 `REPO_CLAIM_PROBE_UNAVAILABLE` |
| `POST /api/repos/{owner}/{repo}/rehost` | 以当前账号重新托管并立即修复（webhook + 验签密钥一次补齐） | 200 `{repo_key, host_user_id, is_hosted, credential_complete, missing, host_status}`；400 `CREDENTIAL_TOKEN_REJECTED_UPSTREAM` / `REPO_KEY_INVALID` / `TOKEN_NOT_BOUND` / `WEBHOOK_SECRET_NOT_APPLICABLE` / `WEBHOOK_URL_NOT_CONFIGURED`；403 `CREDENTIAL_PERMISSION_DENIED` / `NOT_REPO_OWNER` / `PERMISSION_DENIED` / `REPO_ADMIN_REQUIRED` / `REPO_CREDENTIAL_REJECTED` / `REPO_HOSTED_BY_OTHER` / `REPO_CLAIM_FORBIDDEN` / `REPO_UNOWNED_REQUIRES_CLAIM` / `REHOST_FORBIDDEN`；404 `REPO_NOT_FOUND` / `USER_NOT_FOUND`；409 `REPO_MOVED` / `REPO_DELETED` / `REPO_PLATFORM_AMBIGUOUS` / `REPO_HOST_CONFLICT`；502 `CREDENTIAL_VERIFY_FAILED` / `REHOST_REPAIR_FAILED` / `WEBHOOK_ACTION_FAILED` / `WEBHOOK_VERIFY_FAILED`；503 `REPO_OWNERSHIP_CHECK_UNAVAILABLE` / `REPO_HOST_CLAIM_FAILED`；429 `REPO_CLAIM_PROBE_RATE_LIMITED`；503 `REPO_CLAIM_PROBE_UNAVAILABLE` |
| `POST /api/repos/{owner}/{repo}/host-request` | 通知当前托管人处理（见下条） | 400 `ALREADY_REPO_HOST` / `REPO_KEY_INVALID`；403 `NOT_REPO_VISIBLE`；404 `REPO_NOT_FOUND`；409 `REPO_NO_HOST` |

这四个动作为**控制台入口**：正常使用路径要跳设置页、选托管人、看缺项清单，所以界面入口
在设置页/仓库卡片。CLI 侧它们不是「没有子命令」，而是由 operationId 生成了子命令后
**在 worker 模式隐藏**（`grape repos --help` 显示 `+14 hidden (user_only)`）；`GRAPE_CLI_MODE=USER|ALL`
或带 `GRAPE_API_TOKEN` 即显形。调用面与其它 `/api/repos` 写接口一致——`x-token-scope` 为
**user_only**（`grape_` API Key / JWT，`tk_` → 403）。

**凭据类别的实际差别（不要误判权限边界）**：

| 凭据 | 托管人归属校验（`NOT_REPO_OWNER`） | 说明 |
|---|---|---|
| 浏览器 JWT | 会校验：非该仓 `host_user`、也非该仓上游 `admin`/`owner`、也非平台管理员 → 403 | 人点界面的主路径 |
| `grape_` API Key | **同样校验**（Issue #7632：API Key / `tk_` 是服务凭据，不再视为平台管理员级） | 只有 `role=admin` 令牌或 `is_platform_admin` 才免检；调用仍写审计行 |
| `tk_` 会话令牌 | 不进这层（作用域校验直接 403） | agent 任务用 |

也就是说：API Key 不再能「以服务身份」越过「托管人是谁」这道判定；需要由他人处理时走
`host-request` 通知托管人，或由该仓 VCS 管理员/组织所有者（admin/owner）经归属闸门接管
（`/host`、`/repair-host`，落 `repos_host_takeover` 审计）。
`repo_credential_guard` 的 409 `REPO_CREDENTIAL_INCOMPLETE` 是这些动作的**消费侧**守卫
（流水线派发前拦），不是写入口。

**无主仓的「认领」另有一道闸（Issue #7632 越权收口）**：托管人为空（未登记，或历史路径 A
留下的 `host_user_id=0`）时，`/host`、`repair-host`、以及写长期凭据的
`bot-token` / `webhook/rebuild` / `webhook/secret` / `rehost` 都要求调用者是
①平台管理员，或②该仓已登记归属组织的 owner/admin，或③该仓上游**仓库管理员/组织所有者**（`admin`/`owner`，普通 maintainer 不够）；
三者都不成立 → `403 REPO_CLAIM_FORBIDDEN`；上游探测未完成（限流或故障，拿不到结论）**不等于权限不足**：返回 429 `REPO_CLAIM_PROBE_RATE_LIMITED` 或 503 `REPO_CLAIM_PROBE_UNAVAILABLE`，`detail` 带 `retryable:true`，文案提示稍后重试（Issue #8187）。
**已登记归属即封口**：①或②有记录、但调用者不是该组织 owner/admin 时直接 403，**不再**触发
上游探测——否则「仓归某组织 + 调用者恰好是该仓上游管理员」会绕过组织边界。只有①②完全
没有记录（真无主仓）才用③。
进程内的装配路径（组织装配、场景自动装配，不走 HTTP）不受这道闸限制。

---

## POST /api/repos/{owner}/{repo}/repair-host — 修复托管
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{owner}` `{repo}` |
| 出参 | `{"ok": true, ...}` |
| 返回 | 200；未托管 404；**失败一律非 2xx**（Issue #7632：403 权限 / 409 `webhook_mismatch` / 429 限流 / 502 其它上游失败；归属不可判定时 503 `REPO_OWNERSHIP_CHECK_UNAVAILABLE`；认领探测未完成时 429 `REPO_CLAIM_PROBE_RATE_LIMITED` / 503 `REPO_CLAIM_PROBE_UNAVAILABLE` 且 `retryable:true`（Issue #8187），失败体在 `detail`，字段同 `{status, host_status, step, missing, message}`） |
| 返回（限流，Issue #6160） | **429**（bot 维护者/权限查询限流），`error_code=RATE_LIMITED` + `retryable` + `retry_after`，响应头 `Retry-After`；webhook 查/建阶段限流同样落 429，`detail` 带 `step=query_webhook\|create_webhook`、`retryable`、`retry_after`（不再回 `200 + status:error`） |

设置页「一键修复」的调用顺序是 `webhook/rebuild` → **`repair-host`**（Issue #8322 起
不再调用 `rehost`，修复不会更换托管人）：两个入口共用统一权限闸门 `_require_repair_hosting`，
权限类错误（如他人托管、无主需认领）不会重复请求第二步，前端直接提示当前托管人是谁；
需要更换托管人时单独调用 `/rehost`（显式授权 + CAS + 审计）。

### 失败响应契约与探活自愈

**失败响应契约**（两个端点**不一样**，别一概而论）：

- `POST /api/repos/host`：**状态语义未变**。它的每条失败出口在既有实现里就是
  `raise HTTPException(400/403/404/409/422/429/502/503)`，本 PR 只是把声明补进 OpenAPI。
- `POST /api/repos/{owner}/{repo}/repair-host`：**有 breaking**。既有实现里
  「查询 webhook 失败 / 复用冲突(`webhook_mismatch`) / 创建 webhook 失败 / 建完仍无 hook」
  这四条分支是 `return {...status:"error"...}` → HTTP **200**；本 PR 改为抛
  409/429/403/502（`detail` 字段集不变：`status/host_status/step/missing/message`，
  限流另带 `retryable/retry_after`）。已登记 `repos_repair_host` 失败响应 breaking
  （`contracts/required_operations.json`，`since=2.3.1rc1`，随发版进
  `contracts/released/<version>.json`），发布说明须点名「按 2xx 判成功、从 body 读
  `status`」的调用方需改为按状态码判失败、按 `error_code` 分流。

**不做兼容开关**：把 `repair-host` 默认回 200 等于把本次修复（失败被当成功 → 对账在错误
状态上决策）撤回去，是 #7632 的事故形态本身；所以只登记 breaking，不提供 legacy 出口。
成功响应仍是 200；半截托管用 `is_hosted`/`host_status` 判定，不要仅凭状态码
（见 #6425 的 `repos_host` 200 语义登记）。

**探活自愈**：定时探活不再跳过 `webhook_id=0` 的托管行——托管过的行若上游已存在指向本平台
回调的 hook，会把 id 回填（**不动验签密钥**，审计 `repos_webhook_backfill`）；没有才置
`webhook_missing` 待修复。只登记/浏览过、从未托管的行不探，避免误报。

---

## POST /api/repos/{owner}/{repo}/vcs-health/reset — 清除仓库 VCS 熔断（Issue #3759）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

上游 VCS 已不存在的孤儿仓库卡被熔断（`vcs_missing`）后，仓库内逐 issue 读不再打上游。
重绑 provider 或确认上游已恢复后调用本端点清除台账，下一次读自动重新探测。

**口径（QA 复审 Optional）**：`vcs_missing` = **平台仓储读凭据在该仓库上读不到**，不等于
「仓库已从上游删除」——私有仓/机器人被移出协作者时上游 `/repos/{owner}/{repo}` 同样返 404。
出现熔断先核对机器人在该仓的可见性（协作者/组织成员），再决定是否 `reset`：凭据修好后
`reset` 即恢复；仓库确已删除则保持熔断（熔断期逐 issue 读 0 上游请求）。

| Path | `{owner}` `{repo}` |
| 出参 | `{"repo_key", "before": {"vcs_status", "vcs_missing_since", "vcs_last_error_code"}, "after": {"vcs_status", "vcs_fail_count"}, "message"}` |
| 返回 | 200（幂等）；403 无仓库权限 |

---

## GET /api/repos/bot-token/{owner}/{repo} — 获取仓库 bot token

> scope（x-token-scope）：**user_only**

| Path | `{owner}` `{repo}` |
| 出参 | `{"bot_gitcode_token": "***", ...}`（脱敏） |
| 返回 | 200；未配置 400 |

---

## PUT /api/repos/bot-token — 设置仓库 bot token
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（BotTokenBody）：`{"full_name": "owner/repo", "bot_token": "..."}`

| 出参 | `{"ok": true}` |
| 返回 | 200 |

---

## GET /api/repos/deploy-url/{owner}/{repo} — 获取部署 URL

> scope（x-token-scope）：**user_only**

| Path | `{owner}` `{repo}` |
| 出参 | `{"deploy_url": "..."}` |
| 返回 | 200 |

---

## PUT /api/repos/deploy-url — 设置部署 URL
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（DeployUrlBody）：`{"full_name": "owner/repo", "deploy_url": "..."}`

| 出参 | `{"ok": true}` |
| 返回 | 200 |

---

## POST /api/repos/remove — 解除托管
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（RepoAction）：`{"full_name": "owner/repo"}`

| 出参 | `{"ok": true, ...}` |
| 返回 | 200；失败 `403`（`REPO_ADMIN_REQUIRED` / 非原托管人 / 上游明确 deny）、`429`（上游限流，带重试秒数）、`502`（上游权限数据取不到，fail-closed，**不是**「你没有权限」） |

> 解除托管前的 VCS 侧复核是三态：上游明确 deny → `403`；限流 → `429`；拿不到权限数据 → `502`。
> 把「拿不到」和「没权限」分开，客户端不要一律按 403 提示改权限。`/api/repos/migrate` 同源同口径。

---

## GET /api/repos/{owner}/{repo}/project-info — 项目知识
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token 均可）
> 会话 token 调用需**仓库作用域匹配**（token 绑定的 repo_key 与 `owner/repo` 不一致 → 403）；
> JWT / API Key 维持用户通道现状。

| Path | `{owner}` `{repo}` |
| 出参 | `{repo_key, files: map<string,string>, files_index: [{path, bytes, available, reason_code}], meta}` |
| 出参-形态 | `files` 为 path→content 字典（权威形态）；`files_index` 为同一数据的有序列表投影，按列表契约遍历即可，无需改字典消费方 |
| 出参-降级 | `meta.degraded=true` 时 `meta.degraded_reason={code, detail, stage}` 给出机器可读原因，`meta.fallback=[{source, command}]` 给出可直接执行的替代取数（command 含 `<owner>/<repo>/<branch>` 占位符，如 `grape git-repo tree --owner <owner> --repo <repo> --ref <branch> --depth single` / `grape git-repo contents --owner <owner> --repo <repo> --path README.md --ref <branch>`）；`meta.sections_available` 标注各章节是否有真实内容（勿字符串匹配字面 `N/A`）；`meta.engine_version` 只含版本串 |
| 返回 | 200；403 会话 token 仓库作用域不匹配 |

`meta.degraded_reason`（Issue #2140，机器可读原因码，`degraded=true` 时非空、`degraded=false` 时为空串）：
`no_source`（仓库为空：无分支/无提交）/ `worktree_prepare_failed`（分析工作树准备失败：克隆/检出/权限/网络）/ `codegraph_unavailable`（codegraph 缺失或未索引）/ `analysis_error`（分析过程异常）/ `unknown`（无法归类兜底）。`meta.note` 首句声明原因类别（人类可读），调用方可仅凭 `degraded_reason` 选择降级路径，无需额外 `tree`/`contents` 探测确认空仓。判定优先级：`no_source` 先于 `codegraph_unavailable`（codegraph 缺失环境下空仓仍返回 `no_source`）；构建期分布式锁丢失归为 `unknown`。

---

## GET /api/repos/{owner}/{repo}/scene-recommend-config — 获取场景推荐配置
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{owner}` `{repo}` |
| 出参 | 场景推荐配置（入口场景 + 路由规则） |
| 返回 | 200 |

## PUT /api/repos/{owner}/{repo}/scene-recommend-config — 保存场景推荐配置
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（SceneRecommendConfigBody）：`{scene_id, fallback_scene, ...}`

> 写入时自检：`scene_id` 必须存在于当前场景列表中（`fallback_scene` 同理），否则报错。

| Path | `{owner}` `{repo}` |
| 出参 | `{"ok": true}` |
| 返回 | 200；400 场景不存在 |

---

## POST /api/repos/{owner}/{repo}/vcs-role/refresh — 刷新仓库 VCS 角色权限
> scope（x-token-scope）：**user_or_admin**（`grape_` API Key / JWT / 平台管理员 JWT；`tk_` → 403）

请求体可空；管理面可带 `{"user_id": "<target>"}` 刷新指定用户（需组织管理员或平台管理员）。

| Path | `{owner}` `{repo}` |
| Query | `provider`（可选，空则按托管记录解析） |
| 出参 | `{provider, repo_key, target_user_id, vcs_role, vcs_status, state, target, action, granted, revoked, manual_override, trigger}` |
| 返回 | 200；400 `USER_ID_REQUIRED`；403 `PERMISSION_DENIED` |

---

## GET /api/repos/{owner}/{repo}/git-credential — 一次性 git 平台凭据（grape 私有，方案③ CLI 内部使用）
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）

> ⚠️ 非 any gitcode/github/gitlab 平台原生接口——是 **grape 自身能力**：把平台 token 按会话身份
> （chat→用户 token / devops agent→仓库 bot token）以**一次性/短期凭证**形式交 CLI 本地 `git clone/push` 用。

| Path | `{owner}` `{repo}` |
| Provider | 由认证 token 的 `repo_key` 前缀派生（gitcode:/github:），不传 provider 参数 |
| 出参 | `{provider: "gitcode", username: "x-access-token", password: "<一次性 token>", clone_url: "...", expires_in: 600}` |
| 返回 | 200；403 非会话级 token / provider 未接入；502 平台 token 解析失败 |

---

## GET /api/repos/{owner}/{repo}/workspace — 仓库工作区路径（grape 私有）
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）

> ⚠️ 非平台原生——返回 grape 管理工作区（worktree）的本地路径，供 CLI 在本地执行 git。

| Path | `{owner}` `{repo}` |
| Provider | 由认证 token 的 `repo_key` 前缀派生（gitcode:/github:），不传 provider 参数 |
| 出参 | `{workspace: "<本地路径>", clone_url: "https://gitcode.com/{owner}/{repo}.git"}` |
| 返回 | 200 |


---

### PUT /api/repos/favorite — 收藏项目（operationId: repos_favorite_add）

> scope：user_only（`grape_` API Key / Web JWT；会话 `tk_` → 403）。账号级偏好写。

| 入参 | `repo_key`（query，`<provider>:<owner>/<repo>`，须为当前用户可见仓库） |
| 出参 | `{"repo_key": str, "is_favorite": true, "favorite_at": str}` |
| 返回 | 200（幂等：重复收藏保持原 favorite_at，排序稳定）；400 参数非法；401 / 403（含 `tk_` 会话 token）；404 REPO_NOT_VISIBLE |

---

### DELETE /api/repos/favorite — 取消收藏（operationId: repos_favorite_remove）

> scope：user_only（`grape_` API Key / Web JWT；会话 `tk_` → 403）。账号级偏好写。

| 入参 | `repo_key`（query；上游仓库已消失的既有收藏仍可移除） |
| 出参 | `{"repo_key": str, "is_favorite": false, "favorite_at": ...}` |
| 返回 | 200（幂等：未收藏时为 no-op 成功）；400 / 401 / 403 / 404 |
