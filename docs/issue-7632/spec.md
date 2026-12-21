# Issue #7632 规格：托管失败不丢 webhook 凭据

## 问题

托管与修复托管在失败出口按「本次什么都没拿到」写库：`webhook_id` 归零、
`dev_scene`/`bot_username` 被空值覆盖，`webhook_secret` 随之失去与 hook 的对应关系。
库内一旦没有 hook id，按 `webhook_id > 0` 判「hook 是否存在」的读取路径只能把仓库判成
`webhook_missing`——上游其实还有 hook，库内认不出来，重托管只能从零建，建不上就永久停在
不可用。组织归属回收同样把 hook id 清零，等于把「下次去上游核对」的唯一线索删掉。

同族的第二处缺陷在修复入口：建 hook 被上游 403 拒绝时接口仍回 200，前端按
`status === 'ok'` 判成败之外的调用方把「HTTP 200」当修复完成，用户看到成功、仓库实际没修好；
失败文案里也没有可操作原因。

## 目标

1. 失败不是「清空」的授权：调用方没拿到本次 hook id 时，库内 hook id、`webhook_secret`、
   `dev_scene`、`bot_username` 原样保留。
2. 只有显式动作能清空：`webhook_id=0`（该仓确实没有 hook）、身份字段显式传空串、
   显式解除托管。
3. 失败后与上游对账一次：用平台卡的 `find_webhook` 探一次——命中就复用（写回真实 hook id
   并标「待确认」），确认无 hook 才清 id 并把密钥留作可恢复副本，查询失败不动任何状态。
4. 修复失败给出非成功语义：非 2xx + 结构化失败体（`step`/`host_status`/`missing`/
   `error_code`）+ 可操作文案（缺少 hooks 管理权限时指向仓库管理员/所有者凭据）。
5. 组织仓的托管人是组织账号时，同组织 owner/admin 有权重新托管与修复；其余成员维持 403。

## 语义约定

| 入参 | 含义 |
| --- | --- |
| `webhook_id=None` | 保留库内已存 hook id（失败兜底、对账复用路径） |
| `webhook_id=0` | 显式「该仓没有 hook」 |
| `webhook_id>0` | 本次真实登记成功的 hook id |
| `bot_username`/`dev_scene` 不传 | 保留库内已存值 |
| `bot_username`/`dev_scene` 传 `""` | 显式清空 |

## 对账的边界

- 只在失败收尾探一次，同一仓库在冷却窗口内不重复打上游（人工连点修复不该变成对上游的压力）；
  `unknown`（查询失败）同样进冷却，多令牌重试在整轮结束后记一次。
- 对账自身异常不外抛：原始失败语义必须保留，对账只是补充动作，结论无法判定时不改任何状态。
- 上游**确认无 hook** 时只清 `webhook_id`（脏引用会让下一轮删一条不存在的 hook 得 404），
  密钥保留为可恢复副本。

### `find_webhook` 三态契约（复审定稿，2026-12-21）

| 上游事实 | finder 返回 | 说明 |
| --- | --- | --- |
| 命中同 URL hook | `id` | 复用 |
| 读到完整 hooks 列表且无匹配 | `None` | **空列表同样是 `None`（确认无）** |
| 读不到 / 非列表响应 / 重试耗尽 | 抛 `WebhookLookupUncertain` | 无法判定，凭据一律不动 |

**为什么空列表不能当「无法判定」**：GitCode/GitHub/GitLab v5 在「仓库当前没有任何 hook」时
返回 `200 []`；缺 hooks 权限时返回 **401/403**（2026-12-21 用平台 bot token 实测：无权仓
`403`、有权仓 `200` + 非空列表）。首版实现把空列表当 uncertain，导致新建仓、首次托管、
hook 被真删后的修复全部在「查询 webhook」阶段失败（GitHub 基线 200 → 502），是复审打回项。

## 复审修正（2026-12-21，对应复审 3 条 + 2 条次要）

1. **空列表 = 确认无**：`repo_manager.find_existing_webhook` /
   `find_existing_github_webhook` / `vcs.base.GenericVcsProvider.find_existing_webhook`
   全部恢复「空列表 → None」；`403/401/非列表/重试耗尽` 仍抛错。
   对账的 `missing` 分支因此恢复可达（真删场景清脏 id、密钥保留）。
2. **归属接管（第四版：三档）**：`_repo_takeover_override` 不看请求体里的 `org_id`，
   也不接受「namespace 匹配」的旁证。归属证据三档：
   - ① 托管行 `org_id`（托管记录里的组织字段）非空 → 该组织 `owner`/`admin` 放行；
   - ② `organization.org_repo_key` 指向本仓（org_provision 的「归属回收 → 重托管」依赖
     这条记录）→ 同上；
   - ③ ①②都不成立时，调用者在该仓 VCS 侧是**仓库管理员或组织所有者**（GitHub
     `role in (admin, owner)`；GitCode/Gitee/GitLab `access_level >= 50`，40=维护者不算），
     或就是该仓所有者 → 放行。
   第三档与解除托管闸门共用 `_probe_vcs_maintainer`（三态、**不缓存**；解除托管按
maintainer 阈值，接管/认领按 admin/owner 阈值）；
   `deny`/`unknown`（无令牌 / 限流 / 上游不可达）一律 403，普通成员、跨组织一律 403。
   **第三档只服务「接管/修复托管」**：`bot-token` / `rebuild-webhook` /
   `generate-webhook-secret` 等写长期凭据的接口传 `allow_vcs_tier=False`，仍只认原托管人
   或平台 admin。
   接管放行落审计 `repos_host_takeover`（tier / old_host_user_id / new_host_user_id /
   vcs_role；第三档另记 `vcs_tier_enabled`），探测写 `vcs.maintainer.probe` 日志。
   依据：①②是 DB 已发生的事实；③是上游已存在的仓库权限，与「能解除托管就能接管修复」
   同门槛，不引入平台组织角色。

   **边界（架构守护 F1 定稿）**：
   - ①②**有记录**而调用者不是该组织 owner/admin → 直接 403，**不发起任何上游探测**；
     第三档只在「平台对这批归属一个字都没有」的孤儿行上生效。两条路互斥：台账一旦补上
     （验收 3），第三档对该仓自动不再生效。
   - 运维开关 `GRAPE_REPO_TAKEOVER_VCS_TIER`（默认 `1` 开启，`0/false/no/off` 关闭）：
     关闭即整档收回、只保留①②，不改代码不发版；开关状态随接管审计落库，
     可确认线上实际生效的档位。
   - 作用域：第三档只服务 `/host` 与 `/repair-host`；写长期凭据与轮换验签密钥的接口
     （`bot-token` / `rebuild-webhook` / `generate-webhook-secret`）传
     `allow_vcs_tier=False`——关掉的只是第三档，①②（已登记组织归属的 owner/admin）
     照常放行，完整口径是「原托管人 / 已登记组织 owner-admin / 平台管理员」。设置页
     「一键修复」因此排成 `webhook/rebuild` → `rehost` → `repair-host` 三级降级：前两步
     403 时前端自动落到 `/repair-host`，保证「同仓管理员点一键修复」这条路通。
   - 失败即拒绝，不 fail-open：归属反查（`organization.org_repo_key`）异常按「归属未知」
     处理（直接 403、不进第三档），`repair_host` 的归属行读取异常返回 503
     `REPO_OWNERSHIP_CHECK_UNAVAILABLE`——DB 抖动不能让上游角色顶替组织边界。
   - 对账只改已注册行（CS5-16）：`webhook.failure_reconcile` 落库前判 `managed_repo_exists`，
     未注册仓只写托管失败台账 + 审计，绝不 INSERT 托管主表
     （否则 `managed_repo_exists` 由 False 变 True，短路 #671 未注册仓自愈与 bind 的 404 守卫）。
   - 通道身份不算权限身份：`tk_` 会话令牌与 `api_key` 不再被当作平台管理员
     （`_require_repo_bot_token_owner`、`repo_credential_guard._is_platform_admin`）；
     它们若是记录在案的托管人仍可操作，但不能绕过别人的归属。
3. **`webhook_pending` 必须活到下一次成功托管/修复**：看板本地判定
   （`insight/routes/dashboard.py::_check_host_status`）过去把「`webhook_id>0` 且状态未知」
   一律清成空串，会把对账落下的 pending 和诊断一起抹掉（实测：第一次打开看板后
   `status=''、error=''`），使 `_binding_hook_ready` 的「未核实」闸门失效、投递静默验签失败。
   现在 pending 原样保留，只有成功的 host/repair/align/org-finalize 显式清。
4. **查询阶段的确定性失败保留可操作文案**：托管入口查 hooks 时，401（凭据失效）/
   403（无 hooks 权限）/ 404（仓库不存在）/ 429（限流）分别映射到既有
   `_gitcode_webhook_502_detail` / 403 permission detail / 429，只有真正说不清的查询失败
   才回通用 502「请稍后重试」。
5. **GitLab 占位行改 `webhook_id=None`**：重托管已登记仓时，后续步骤失败不得清零既有 id。
6. **冷却表并发安全（复审 P3）**：`_FAILURE_RECONCILE_AT` 加模块级 `threading.Lock`，
   读/写/裁剪全部串行——对账入口是同步 def（线程池并发），裸 `sorted(dict.items())`
   与另一线程写入并发会抛 `RuntimeError: dictionary changed size during iteration`。
   `unknown` 也进 60s 冷却（单令牌 `cool_unknown=True`；多令牌整轮结束后记一次）。
7. **对账审计的落库通道（复核结论：已在写，无需登记 mgmt 白名单）**：
   `_audit_webhook_event` 走 `insight.public.audit_track_event` →
   自域审计表（**没有** event_type 白名单）；mgmt
   `auth/audit.py` 的 `EVENT_TYPES` 只作用于 `log_audit`，不作用于这条通道。
   与 `webhook.rebuild` / `webhook.stale_clear` 同源。用例
   `test_issue_7632_audit.py` 直接断言目标表有一行，防止「以为留痕、实际零行」。
8. **不引入平台管理员身份（2026-12-21 第四版更正）**：
   `_host_owner_conflict` 删除 `role=admin` / `is_platform_admin` / `worker` 分支。
   `grape_accounts` 没有 role 列；`is_platform_admin` 只由 `_resolve_user_or_platform_admin`
   注入，`host_repo` 走 `require_no_session_token` 的依赖链产不出它；剩余唯一命中的是
   `is_worker_or_api_key` 的 API Key，等于让任意用户 API Key 绕过已托管归属。
   孤儿行改由第三档（上游 VCS **仓库管理员/组织所有者**，普通 maintainer 不够）接管，见第 2 点；仍是平台角色之外的事实。

## 越权收口：无主仓的「认领」闸门（第六版）

托管人为空（未登记，或历史路径 A 留下的 `host_user_id=0`）时，三个入口原本只要求
「存在感」：

- `/host` 对未登记仓没有任何成员校验——任意登录用户点一次托管就能把别处仓库注册进平台
  并写 `host_user_id`；
- 写长期凭据的闸门在 `host_user_id` 为空时直接放行——该仓任意成员（含只读协作者）都能
  塞一个长期 bot 令牌；
- 未注册仓的 `repair-host` 只自证「能读到仓」——公有仓对任何人都可读。

统一口径（`_claim_allowed`），与接管共用 `_recorded_ownership`（同源同规则）：①平台管理员，
或②该仓已登记归属组织的 owner/admin。**①②有登记归属但不是管理员、或归属读不出 → 直接
拒绝，不回落上游探测**——否则「`org_id` 指向某组织 + 调用者是该仓上游 maintainer」会绕过
组织边界。只有①②完全没有记录（真无主仓）时，才用上游 **admin/owner**（仓库管理员或组织所有者）判定，且该
第三档同样受 `GRAPE_REPO_TAKEOVER_VCS_TIER` 控制（开关关闭即整档收回，与文档承诺一致）。
三者都不成立 → `403 REPO_CLAIM_FORBIDDEN`。
适用范围：`/host`、`repair-host`（**含已注册但 `host_user_id` 为 `0`/空的历史路径 A 行**，
复审 CS3-08）、`bot-token`、`webhook/rebuild`、`webhook/secret`、`rehost`。
进程内装配路径（org_provision、场景自动装配，`request is None`）不受此闸——它们由平台
自己发起建仓，不经过人。

## 本单不做（复审列出、明确留给后续）

- **存量空壳行的自动发现**：探活（`repos.py` 的 `if not expected_wh: continue`）仍只扫
  `webhook_id>0` 的行；`webhook_id=0` 的存量空壳行只能靠人工/修复入口触发。要自动发现需
  按仓枚举上游 hooks（新的周期扫描），本单不引入新调度。（对应验收 2 / 验收 5 的用例。）
- **失败行写组织归属（`org_id`/`is_org_repo`）**：归因写入属新的写面，本单不改 provisioning
  台账；归属补齐后第三档对该仓自动失效（与第 2 点互斥）。（对应验收 3。）
- **托管前主动校验 hooks 权限 / 失败降级 bot 重试**：本单只做失败出口的可操作文案与一次
  对账，不做前置探测，也不做自动换 bot 身份重试。（对应验收 4 的前置环节；已落地的部分是
  失败非 2xx + 可操作文案 + 审计。）

## 未注册平台

调用方点名的 platform/type 不在平台卡目录时返回 422 `PLATFORM_NOT_REGISTERED`。托管入口会按
token 可用性兜底改写 provider，若不显式拒绝，仓库会被托管到另一个平台，repo_key 前缀与
webhook 地址跟着错。

## 验收

1. 失败兜底写库后，库内 `webhook_id`/`webhook_secret`/`dev_scene`/`bot_username` 不变。
2. 对账命中：真实 hook id 写回并标「待确认」；确认缺失：清 id 留密钥；查询失败：不动状态。
3. 修复建 hook / 查询 hook 失败返回非 2xx，`detail` 带步骤、缺失项、稳定错误码与可操作文案。
4. 组织管理员可修复被个人归属判据拦下的组织仓；普通成员仍 403。
5. 显式解除托管、显式传 0 或空串时才发生清空。
6. 既有测试通过，新增用例覆盖以上各条，并包含未注册平台拒绝、纯 PAT 链路不触 OAuth、
   本分支正向路径三类。
## 契约变更的落地约定（架构守护 F2）

失败出口从「`200` + `body.status=error`」改为非 2xx（`403`/`409`/`429`/`502`，
参数校验仍是 `422`）。这是**对外契约的断代**，落地方案如下，不靠口头承诺：

1. **已适配方**：前端 `api.js` 走 catch + `detail` 分支；`help/api/openapi-baseline.json`
   已为 `/api/repos/host`、`/api/repos/{owner}/{repo}/repair-host` 声明
   `200/403/409/422/429/502`；`help/api/02-repos.md` 的返回码表同步。
2. **需适配方**：任何「按 2xx 判成功、从 `body.status` 读失败」的外部调用方——它们的
   失败分支会落进默认分支（读到 4xx 响应体而不是 `{status:error}`）。发布说明必须点名。
3. **契约登记**：随下一次发版在 `contracts/released/<version>.json` 登记响应语义
   （当前该文件只记 operationId，不表达响应体形态），发版说明列 breaking change。
   本 PR 不擅自改 `contracts/released`，避免绕过发版流程。
4. **回滚预案**：若出现未预料的强依赖，加 `?legacy_error_body=1`（或等价开关）
   让指定调用方继续拿 `200 + status:error`；此前不实现——两条失败语义长期并存本身
   就是 #7632 要消灭的东西（「按 200 判成功」是事故的放大器）。
5. **不涉及数据迁移**：失败只影响响应形态；库内凭据的去留由对账决定，回滚不需要修数据。

## 契约变更的落地方式（架构守护 F2，已落地）

失败响应从「200 + body.status=error」改为 4xx/5xx 是对外 breaking change，落地面三处齐备：

1. **单一事实源登记**：`contracts/required_operations.json` 的 `breaking_changes.changes`
   增两条（`repos_host` field=失败响应、`repos_repair_host`），带 was/now/reason/migration/
   since/pr；契约根 `x-changelog.breaking` 由它渲染，CLI 与发布公告同源。
2. **默认兼容、fail-closed 显式开启**（同仓先例 #7056）：默认仍回 `200 + status=error`
   （新增 `degraded`/`degraded_reason` 增量字段），按 2xx 判成功的既有调用方不受影响；
   传 `?strict_error_body=1` 或请求头 `X-Grape-Error-Contract: strict` 才返回 4xx/5xx，
   Web 控制台已在 `_makeHeaders` 统一带头。
3. **发布期动作**：`contracts/released/{version}.json` 是发布产物，只在 promote 时由
   `scripts/regenerate_openapi.py --release-snapshot` 冻结；本 PR 不动它，由发布负责人按
   `since=2.3.1rc1` 随版本发布。兼容出口的退场时间同样由维护者定。

## 验收 2 已落地（探活覆盖 webhook_id=0）

`_probe_stale_repos` 不再对 `webhook_id=0` 一律跳过：托管过的行仍查上游 hooks，命中指向
本平台回调的 hook 就回填 id（`set_managed_repo_webhook_id`，只写 id 不动密钥，审计
`repos_webhook_backfill`），没有才置 `webhook_missing`。只登记/浏览过（`host_user_id` 空
且 `host_status` 空）的行仍然跳过，避免把「登记过」误报成「webhook 丢失」。
