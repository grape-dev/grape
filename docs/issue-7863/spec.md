# Issue #7863 — 用户管理域前端慢接口治理

## 目标

基于 2026-12-23 09:23 至 2026-12-24 09:23（CST）faro 基线，对用户管理域 28 个慢接口
逐项定位根因并实施优化；保持响应字段、权限、分页/筛选与组织隔离语义不变。

## 口径与基线

- 口径：`faro.tracing.fetch` 按路由模板聚合，24h 窗口，`n>=20 && p95>=1s` 或
  `n>=10 && p95>=3s`，排除 `/api/task-logs/{task_id}/stream`。
- 基线：28 接口，70,012 次调用，累计等待 328,879 秒。
- 分档：P0 = `/api/auth/refresh`、`/api/repos/member`、`/api/repos/deploy-url/{owner}/{repo}`、
  `/api/repos/managed`；P1 = 其余 12 项；P2 = 其余 12 项。

## 共享根因（影响清单内多数接口）

1. **请求读路径持进程级 `db_lock`**：列表、鉴权状态、组织/成员查询、凭据读取普遍
   `with db_lock`，长事务持锁时所有只读请求排队，表现为 p95 长尾（member p95 14.3s、
   managed p95 30.0s、deploy-url p95 4.9s）。
   - 修复：只读 helper 改走 `kernel.bulk_read.reader("mgmt"/"runtime"/"insight")`
     免锁通道；组织/账号/凭据/仓库读取沿用仓内既有免锁范式。
2. **列表装配全表扫描 + N+1**：`_filter_repos` 原本读取全库 `managed_repos`，并把全库
   key 交给凭据完整性/推送健康投影；`/repos/managed` 与健康投影逐仓查
   `managed_repos`/`grape_t_repo_credentials`/`user_credentials`。
   - 修复：托管行只按本次列表 repo_key 批量读取（`IN` 分片）；新增批量
     `managed_repo_push_targets_bulk`、`repo_has_bot_credential_bulk`；
     `managed_repo_credential_states` 按 key 查 rc 非空集合，不再全表扫描；
     `/repos/managed` 的 `has_bot_token` 与推送健康一次批量计算。
3. **登录渠道目录逐渠道回表**：`/auth/providers` 对每个渠道重复查询
   `grape_t_oauth_channels` 两次判 configured。
   - 修复：`_catalog_from_object` 直接用已取回的渠道行密文批量判定，仅两列皆空时回落
     历史 meta 口径。
4. **多平台回源串行**：`/repos/sync` 按 provider 串行拉取，回源耗时=各平台之和。
   - 修复：复用 member 的线程池并行回源与截止时间，与非 401 错误语义保持一致。

## 逐接口根因与措施

| 接口 | 分档 | 根因定位结论 | 修复/优化措施 |
|---|---|---|---|
| `/api/auth/refresh` | P0 | 鉴权状态查询 `get_status_and_token_version` 取 `db_lock`；刷新高频（14,988 次/24h）时与写事务/列表请求排队；token 轮换本身为纯 CPU。 | 状态查询改走 `reader("mgmt")` 免锁读；保留 5s 状态缓存与 token_version 立即失效语义；审计落盘保持既有契约。 |
| `/api/repos/member` | P0 | `_filter_repos` 全表读 `managed_repos`，并对全库托管仓逐仓做凭据状态/推送健康查询（N+1），叠加多处 `db_lock` 读，造成 p95 14.3s、>3s 占比 34.7%。 | 托管行按列表 key 批量读取；推送凭据归属/bot 凭据批量预取；rc 非空 key 按需查询；关注/分组/成员/用户仓库缓存读改免锁通道；保持 SWR/singleflight/`?refresh=1`/组织隔离语义。 |
| `/api/repos/deploy-url/{owner}/{repo}` | P0 | 鉴权状态 + `resolve_managed_repo_key` + `deploy_url` 查询均为 `db_lock` 读；高并发下排队放大尾部延迟。 | 三处只读查询全部改免锁通道；URL 校验/响应语义不变。 |
| `/api/repos/managed` | P0 | 逐仓 `repo_has_bot_credential`（每仓 1~3 次查询）、推送健康逐仓查托管归属/bot 凭据，且列表解密每条 webhook 密钥，形成 N+1 + 重 CPU；叠加 `db_lock` 读。 | `has_bot_token` 批量判定；推送健康批量预取归属/bot/到期日；列表读取 `get_managed_repos(include_secrets=False)` 跳过无关密钥解密；列表涉及读改免锁通道。 |
| `/api/orgs/{org}/provision` | P1 | 每次轮询查 `organization` + 成员角色均持 `db_lock`；高频 17,200 次/24h 时被写锁阻塞。 | `org_db.get_org`/`get_member_role` 改免锁只读；返回字段与轮询语义不变。 |
| `/api/orgs` | P1 | `list_user_orgs` 及能力视图依赖的组织读持 `db_lock`。 | `list_user_orgs` 改免锁只读；能力批取逻辑保持。 |
| `/api/auth/providers` | P1 | `_catalog_from_object` 每个渠道调用 `channel_configured`，内部再回表两次（2N 查询），叠加 `_idx` 逐渠道读配置。 | 渠道行内密文直接判 configured（`configured_from_row`），两列皆空才回落历史 meta；展示序/字段不变。 |
| `/api/auth/profile` | P1 | 账号、托管仓库、平台关系/PAT/身份扫描多处 `db_lock` 读 + 逐平台 `get_credential`。 | 账号与托管仓读改免锁；`get_credential` 增 `read_only` 供读路径；`list_platform_links(read_only=True)` 接通既有免锁口。 |
| `/api/auth/platform-links` | P1 | 关系/身份/PAT/可用性四次读均走 `db_lock`。 | `list_platform_links`/`get_credential`/`list_platform_links(strict)` 读侧改免锁；存在性、`needs_reauth` 与自愈剪枝语义不变。 |
| `/api/orgs/{org}` | P1 | 成员校验 + 组织详情 + 角色三次 `db_lock` 读。 | 三个 `org_db` 读原语改免锁只读。 |
| `/api/orgs/{org}/repo-map` | P1 | 成员/组织前置校验与 `list_org_repos` 等 `db_lock` 读；地图数据读取链同样排队。 | `_require_*` 依赖的组织/成员/仓库读改免锁；地图读模型无外部调用。 |
| `/api/orgs/{org}/repos` | P1 | `_require_member` + `list_org_repos` 持锁，仓库多时排队。 | 组织/成员/`list_org_repos` 改免锁只读。 |
| `/api/orgs/{org}/members` | P1 | 成员校验 + 成员列表 JOIN 账号持锁。 | `is_org_member`/`get_org_members` 改免锁只读。 |
| `/api/repos/{owner}/{repo}/vcs-role` | P1 | 外部 VCS 角色探测（`/user` + 权限端点）为网络 IO；叠加 `require_org_member`/`resolve_managed_repo_key`/平台 token 查询持锁。 | 组织/成员/repo_key 解析/token 读改免锁；外部探测保留语义与超时/降级分支（p95 受上游 RTT 约束，阶段目标为去掉本地锁等待并依赖上游超时）。 |
| `/api/repos/sync` | P1 | 多平台串行回源 + 逐仓组织/托管装配，p95 21.1s；手动同步路径被外部 VCS RTT 放大。 | 改为线程池并行回源并受 `MEMBER_REFRESH_DEADLINE` 约束；`_filter_repos` 批量装配；组织判定改免锁。 |
| `/api/orgs/{org}/dispatches` | P1 | 前置成员/组织读持锁；列表查询两次 `db_lock` + 目标计数。 | 组织/成员读与批次/目标计数查询改免锁只读；分页/过滤/计数字段不变。 |
| `/api/authz/effective` | P2 | 权限解释走 authz 独立存储与缓存，无用户管理域 DB 列表装配；低调用（171 次/24h），主要耗时为 authz 查询/日志。 | 保持现有 authz 判定实现（含 decision 日志）不变；阶段观察 authz 存储层，不在本单改动权威判定链。 |
| `/api/repos/host` | P2 | 托管写流程同步执行 webhook/bot 上游调用，耗时为外部 VCS RTT；低调用（31 次/24h）。 | 保持托管幂等/失败分类/审计语义不变；属写路径外部依赖，阶段目标为失败快速返回与重试提示，不改响应契约。 |
| `/api/auth/me` | P2 | 账号读 + 身份/token 过期读持锁；低调用。 | 账号读改 `get_grape_account_by_id_read`，`has_password` 改免锁只读。 |
| `/api/auth/beta-eligibility` | P2 | 账号/身份读取异常兜底路径持锁。 | 账号读改免锁 `get_grape_account_by_username_read`；未知/白名单兜底语义不变。 |
| `/api/repos/create-targets` | P2 | 以平台 namespaces 外部探测为主，已有跨 provider 并行与缓存。 | 保持既有缓存/并行动作；阶段目标为命中缓存时毫秒级，未命中受上游 RTT 约束。 |
| `/api/repos/migrate-orgs` | P2 | 组织列表查询持锁，低调用。 | 读路径受 org_db 免锁改造覆盖；返回组织列表/个人登录名不变。 |
| `/api/orgs/{org}/users` | P2 | 组织成员/用户查询链持锁，低调用（36 次/24h）。 | 组织/成员读原语改免锁只读。 |
| `/api/settings/credentials` | P2 | 逐平台 `get_credential` 与身份读取持锁，状态键计算多次回表。 | `get_credential(read_only=True)` 接通免锁读；保留 PAT/OAuth/broken/到期/legacy 键语义。 |
| `/api/auth/login` | P2 | 密码校验 bcrypt 为固有 CPU 成本；账号查询持锁；低调用（62 次/24h）。 | 保持登录安全策略/throttle/密码升级逻辑；读锁随账号读优化收敛，p95 主要由 bcrypt 与安全策略决定。 |
| `/api/settings/llm-credentials` | P2 | 已走 `reader()` 免锁读，单表查询。 | 保持既有免锁实现，无额外改动需求。 |
| `/api/repos/check-name` | P2 | 上游 `verify_token` + `get_repo_info` 两次外部调用为绝对耗时；低调用（10 次/24h）。 | 保留非法名零上游早退；外部调用受平台 RTT 约束，阶段目标为保持单次校验链不新增回源。 |
| `/api/auth/login/gitcode` | P2 | OAuth 登录重定向构造，渠道配置走 TTL 缓存；低调用（27 次/24h）。 | 渠道目录/配置读取共享本单免逐渠道回表优化，登录协议与安全校验不变。 |

## 验收与复测

- 行为回归：现有测试 + 新增 `tests/mgmt/test_issue_7863_user_mgmt_slow_api.py` 覆盖
  列表装配只处理范围内仓库、批量 bot 凭据判定与单仓判定同口径。
- 复测：同一 faro 路由模板聚合与 24h 窗口，对比 p95 与累计等待；核心接口目标
  p95 <= 1s，外部 VCS/上游依赖接口说明 RTT 约束。
