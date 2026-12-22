# Issue #7632 方案

## 写侧：`add_managed_repo` 区分「保留」与「清空」

`webhook_id` 增加 `None` 语义表示保留存量（`0` 仍是显式清空）。`dev_scene` /
`bot_username` 同为 `None` 保留哨兵：三者未传（`None`）时 UPDATE 写回已存值（等价于
不改），显式传值才覆盖；INSERT 落空值。

调用方按语义传参：失败兜底与对账复用传 `webhook_id=None` 且不动身份字段；显式解除托管
传 `0` 并显式清空身份字段。

## 归属回收：保留 hook id

`clear_managed_repo_org_binding` 只退归属字段，`webhook_id` 保留并落 `webhook_pending`
待确认状态。理由是对账需要 hook id 作线索：清零之后既认不出上游 hook，也无法区分
「hook 丢了」与「从没建过」。

## 对账：`reconcile_after_host_failure`

入参仓库标识、平台 token、owner/repo、webhook 地址与本次失败原因，返回
`{repo_key, action, webhook_id}`：

| action | 触发 | 库内动作 |
| --- | --- | --- |
| `reused` | 上游返回 hook | 写回 hook id（身份字段保留），状态转 `webhook_pending` 并记失败原因 |
| `missing` | 上游确认没有 | 只清 `webhook_id`，`webhook_secret` 留作可恢复副本，状态 `webhook_missing` |
| `unknown` | 查询抛错 | 不动凭据、不写状态（调用方已落的失败态保留） |
| `cooled` | 冷却窗口内已探过 | 无 |
| `skipped_no_token` | 无 token / 平台卡无 `find_webhook` | 无 |

`find_webhook` 三态契约：返回 hook id = 命中；返回 None = 已读到完整 hooks 列表且
确认无匹配（空列表同样是「尚无 hook」，是首次托管与删净后重托管的常态）；抛错 = 无法
判定（权限不足的 401/403、非列表响应、网络失败或重试耗尽——这些平台均以状态码拒绝，
不会折成空列表，因此空列表不受怀疑）。托管入口在确认无匹配后继续建 hook；建 hook 撞上
同 URL 重复（上游 422）时由失败出口对账兜底。对账只在「确认无」时清 hook id。

异常只留日志与失败计数：对账不得盖掉造成失败的原始异常。接入点是 `host_repo`
（GitHub 与通用分支）、`repair_host`（查询/复用 409/建 hook/无 id）、
`create_new_repo` 终态失败，由 `_post_failure_reconcile` 统一吞错包装。

## 修复入口：失败非 2xx

`_raise_host_failure(result, error_code)` 把既有失败体原样作为 `detail`，补 `code`/
`error_code`，按错误类别定状态码：429 限流、403 权限/凭据、409 `webhook_mismatch`、
其余 502。前端 `.catch` 读 `detail.message`，因此状态码就是成功/失败的唯一分界。

失败文案仍由 `_HOST_ERROR_TEXT` 渲染，权限类覆盖「缺少 hooks 管理权限 → 用仓库管理员/
所有者凭据或授予机器人管理员权限」。

## 组织仓放行

`check_repo_access` 对组织仓（托管人是组织账号）按个人归属判定必然 403。已登记仓在该
判据抛错时再查一次 `_repo_takeover_override`。**复审定稿（2026-12-21 第四版）**：

- 归属证据三档，前两档是 DB 已发生的事实，第三档是上游 VCS 事实：
  ① 托管行 `org_id` 非空 → 该组织 `owner`/`admin` 放行；
  ② `organization.org_repo_key` 指向本仓（组织创建时登记的载体仓）→ 同上；
  ③ ①②都不成立时（VCS 组织命名空间下的仓在平台 `organization` 里没有对应行，这是
     常态而非例外），调用者在该仓 VCS 侧是 `admin`/`owner`（GitHub 看 role，
     GitCode/Gitee 看 access_level>=50）→ 放行；普通 maintainer 不够。
- 第三档与「解除托管」闸门 `_check_unmanage_vcs_permission` 共用 `_probe_vcs_maintainer`
  三态探测与同一阈值：能解除托管的人就能接管修复，不会出现「能拆不能修」的错配。
- 三态口径：`pass` 放行；`deny`（确定性低于 maintainer）403；`unknown`（无令牌 / 无身份 /
  限流 / 上游不可达）一律 403。**不缓存任何权限结论**——缓存会造成「权限收回后仍放行」的
  陈旧授权，而任何 TTL 取值都缺乏变更频率的实测支撑。
- 可追溯：接管成功落审计 `repos_host_takeover`（repo_key / tier / old_host_user_id /
  new_host_user_id / vcs_role）；每次探测写结构化日志 `vcs.maintainer.probe`（不含 token），
  接管争议与事故复盘能证明「当时上游返回了什么」。
- **作用域限制（安全评审）**：③只服务「接管/修复托管」（`/host`、`/repair-host`）。
  写长期凭据或轮换验签密钥的接口（`bot-token`、`rebuild-webhook`、`generate-webhook-secret`）
  走 `allow_vcs_tier=False`，仍只认原托管人或平台 admin——不把放行面从「能修托管」扩到
  「能换长期凭据」。
- 请求体自报的 `org_id`、`org_repo_owner` namespace 都不作归属证据。

反例：只判「调用者是某组织 owner/admin」时，任意组织管理员可接管
`org_id='' + host_user_id=他人` 的孤儿行。第三档解决的正是「原托管账号权限不足、同仓
VCS 管理员被当外人」的死锁；它不引入任何平台组织角色，只承认上游已存在的仓库权限，
且与解除托管闸门同门槛。

**2026-12-21 第四版更正（架构评审 A9 / CS8-05）**：第三档改变了授权模型（从「平台组织
角色」扩到「上游仓库角色」），已同步本方案、`spec.md`、`task.md` 与 PR 描述，并补审计与
探测日志；旧表述「真孤儿行一律 403」作废。

## 失败标记的读侧

`clear_managed_repo_org_binding` 与对账的 `reused` 都落 `webhook_pending`（id 保留、
待核实）。**复审修正**：看板本地判定 `_check_host_status` 必须保留 pending（和它的
host_step/host_error），不得按「webhook_id>0 即正常」清空；否则 pending 在第一次打开看板
后就消失，`_binding_hook_ready` 的闸门失效、未回读到密钥的仓静默验签失败。

## 未注册平台拒绝

`host_repo` 入口先留存调用方点名的 provider，再按平台卡目录校验；未注册返回 422
`PLATFORM_NOT_REGISTERED`，避免 token 兜底把仓库托管到另一个平台。

## 用例落点

- `tests/mgmt/test_issue_7632_host_failure_preserve.py`：哨兵保留/清空语义、归属回收、
  对账三态与冷却、组织管理员放行；**复审新增**：空列表/403 两种 finder 输入的
  对账结论（missing vs unknown）、单令牌 unknown 冷却、pending 被看板刷新保留、
  组织放行四种归属场景（本 namespace / 跨 namespace / 个人空间 / 行内已登记）。
- `tests/mgmt/test_issue_7632_hosting_guard.py`：修复失败非 2xx（403/429/409）与对账认领、
  未注册平台 422、纯 PAT 链路不触 OAuth、复用上游 hook 的正向路径。
- `tests/mgmt/test_issue_7632_zero_hook_scenarios.py`：**复审新增场景文件**——
  仓库当前没有任何 hook（`GET /hooks → []`）时 GitHub 首次托管返回 200 并落 hook id；
  查 hooks 被 403 时返回 403 + 「缺管理员权限」可操作文案（不退化成 502 稍后重试）。
- 既有用例随契约同步：修复失败断言改为 `pytest.raises(HTTPException)` + `detail` 字段；
  `GenericVcsProvider` 契约用例的空列表断言改为 `None`；`test_org_provisioning` 的
  fake host 按真实出口清 host_status；`test_repos_host_provider` 的 hooks fake 返回 `[]`。

## 不做的事

- 不为对账引入后台任务或定时扫描：失败收尾探一次足够，读取侧仍以库内状态为准。
- 不改 `webhook_id > 0` 的既有读取判据：本单让库内状态不再被失败抹掉，判据本身不需要动。
- 存量空壳行（`webhook_id=0`，现网仍有一批）的**自动发现**不在本单：探活仍只扫
  `webhook_id>0`；自动发现需按仓枚举上游 hooks 的新周期扫描，另单评估。
- 失败行写 `org_id`/`is_org_repo` 不在本单：孤儿行改为「组织管理员不得越权接管」，
  归属补齐留给 provisioning 侧。

## 授权模型落地（架构守护 F1）

第三档把「谁能接管托管」的信任根从平台组织角色移到上游 VCS 实时探测。这个模型**不需要
评审在代码里逐行认可，但需要可回退**，所以落地成三件事：

1. **开关**：`GRAPE_REPO_TAKEOVER_VCS_TIER`（默认 `1`）。设 `0/false/no/off` 即整档失效，
   回到①②（平台组织角色）。关掉后死锁会复现——这是有意识的取舍，用来在事故/争议时
   一键收回，而不是让线上一直跑一个没人认账的模型。
2. **审计可证**：第三档放行写 `repos_host_takeover`，detail 带 `tier=vcs_maintainer`、
   `old_host_user_id`、`new_host_user_id`、`vcs_role`、`vcs_tier_enabled`。事后复盘能回答
   「这行是谁换的、凭哪一档、当时开关是开还是关」。
3. **边界互斥**：①②有记录即 403 且不探测；台账补齐（验收 3）后第三档对该仓自动失效。
   作用域只到 `/host` 与 `/repair-host`，写长期凭据的接口永久关闭该档。

## 契约变更落地（架构守护 F2）

失败出口非 2xx 是对外断代。落地顺序固定，不靠口头：

1. 本 PR：补 OpenAPI responses（含 503）+ `help/api/02-repos.md` 返回码表 + 前端错误码词条
   （已完成；`contracts/released` 不动）。
2. **契约按端点分开**：`/host` 既有失败出口全是 `raise`（非 2xx），本 PR 不改其语义；
   `/repair-host` 的 query/mismatch/create/仍无 hook 四条分支既有是 `return dict` → 200 +
   `status=error`，本次改为 409/429/403/502 —— 属真实 breaking，已登记
   `repos_repair_host`（`since=2.3.1rc1`）。不做「默认 200」兼容层：那等于撤回本次修复。
3. 无数据迁移：库内凭据由对账决定。

## 数值来源（复审 B2 补充）

三个数值的出处写在同一处，避免再被当成「注释里承认未测、却按生效值发布」：

- `FAILURE_RECONCILE_COOLDOWN_SEC = 60`
  - 上游配额推导：GitHub 认证 REST API 5000 请求/小时（GitHub Docs「Rate limits for the
    REST API」authenticated 档）⇒ 1.39 req/s；单仓 60s 一查 = 60 次/小时，占该预算 1.2%。
  - 现场观测：本次事故当天人工连点修复 8 分钟 15 次（≈32s/次），60s 窗把同一波连点收敛为
    每仓每分钟最多 1 次上游查询。
- `_FAILURE_RECONCILE_MAX = 4096`
  - 实测（2026-12-21 只读，生产托管表按仓库键统计）：约千行量级、仓数相当，其中
    绝大多数仓已有 hook。4096 = 该量级的数倍，单实例接管全量仍有充足余量。
  - 边界语义：超限按最近使用淘汰最旧条目，只降低节流命中率，不改判定语义。
- `_FAILURE_RECONCILE_TTL_SEC = 600`
  - 下界可推导：10 × 冷却窗（60s），保证仍在冷却中的仓不会被过期裁剪误淘汰而提前再对账；
    上界无需实测——条目过期即淘汰，内存有界。

残余测量项（只影响冷启动抖动量，不改变任何判定语义）：

- 单实例 **60s 窗口内触发失败对账的仓数峰值**：决定 4096 上限的实际占用率。测量方式：
  上线后按 `grape_webhook_alignment_total{outcome=~"reconcile_.*"}` 的 1 分钟速率 × 实例数
  取峰值，连测 7 天；若峰值 > 2048 再抬上限。
