# 附录 B：29 条现状映射与差距清单

> 归属文档：`grape-iam-architecture-design.md`（Issue #4441）
> 代码事实源：基线 `arch-weekly-11-yaw` 提交 `17dc946cc40d573754977adcc724b54088be9f97`（覆盖 Spec v2 所列 24 条，并纳入基线新增 5 条：`account_existence.py`、`beta_apply_email.py`、`beta_apply_verify.py`、`client_ip.py`、`email_crypto.py`）
> 范围：`src/domains/mgmt/auth/` 全部 29 个有效条目。目录下另有空 `__init__.py`（包标记，无逻辑），不计入 29 个有效条目；`dispatch_identity/` 为一个条目（内含 `__init__.py`、`models.py`、`service.py`）。
> 结论口径：复用 / 改造 / 保留 / 废弃，四选一；「保留」表示不进入 IAM 数据模型但仍作为 IAM 的输入或实现细节。

## 汇总表

| # | 条目 | 行数 | 现状职责 | IAM 映射 | 处置 |
|---|------|------|----------|----------|------|
| 1 | `grape_account_db.py` | 2229 | `grape_accounts` + `external_identities` CRUD；账号与第三方绑定分离 | `iam_user`、`iam_idp` | 改造（主数据源保留） |
| 2 | `identity_lifecycle.py` | 757 | `external_identities` 身份行状态机与生命周期服务 | `iam_identity_lifecycle_event` | 改造 |
| 3 | `identity_unbind.py` | 207 | 原子解绑：单语句条件 UPDATE | `iam_user`、`iam_idp`、`iam_identity_lifecycle_event` | 改造 |
| 4 | `identity_email.py` | 112 | 第三方邮箱归一，OAuth 建号/登录判据 | `iam_user.email`、`iam_idp.claim_mapping` | 保留（应用规则） |
| 5 | `email_change.py` | 439 | 邮箱变更编排：值对象/端口/领域服务 | `iam_user.email`、`iam_identity_lifecycle_event` | 改造 |
| 6 | `email_service.py` | 360 | SMTP relay / Resend / DEV 三模式发信 | 无直接表；`iam_security_alert.notified_channels` | 保留（外部通道） |
| 7 | `verification.py` | 516 | 验证码门面：限流 + 发送/校验 + 错误码 | 无直接表（瞬态认证因子） | 保留 |
| 8 | `verification_code.py` | 176 | 验证码值对象：生成/HMAC/UTC，纯计算 | 无直接表 | 保留 |
| 9 | `verification_store.py` | 211 | `verification_codes` 唯一 SQL 落点 | 无直接表 | 保留 |
| 10 | `password.py` | 153 | bcrypt(12) + SHA-256 预哈希 + 旧算法兼容 | `iam_user`（`password_expired_at`、`mfa_enabled`） | 保留（凭据因子） |
| 11 | `login_throttle.py` | 260 | 账号/IP 双维登录失败限流 | `iam_security_alert`（abnormal_login） | 改造 |
| 12 | `providers.py` | 971 | Provider 注册表 + 统一 OAuth 流程/缓存 | `iam_idp` | 改造 |
| 13 | `credential_resolver.py` | 279 | 凭据读侧单点解析（原因码/来源日志） | `iam_credential` | 改造 |
| 14 | `credential_source.py` | 229 | 渠道凭据源抽象，唯一取 client_id/secret | `iam_credential` / vault | 保留 |
| 15 | `credential_cell.py` | 215 | user_id×org 维度管理端凭据格子 | `iam_credential`、`iam_binding_scope` | 改造 |
| 16 | `credential_crypto.py` | 616 | AES-256-GCM 加解密与密钥轮换 | 无直接表（加密实现） | 保留 |
| 17 | `vault.py` | 92 | 统一凭据库，全系统唯一持明文 | `iam_credential` | 保留（明文唯一处） |
| 18 | `audit.py` | 664 | append-only 审计 + 哈希链 | `iam_audit_log` | 改造（并入统一审计） |
| 19 | `auth_guards.py` | 381 | OAuth 流程与生命周期守卫组件 | 判定层 PEP | 改造（PEP 适配） |
| 20 | `repo_roles.py` | 183 | 实时查 VCS collaborator permission 判 admin | `iam_repository`、`iam_repo_member`、`iam_repo_group_member` | 改造 |
| 21 | `dispatch_identity/` | 199 | 派发身份：值对象/枚举 + ORM 读账号 + TTL 缓存 + off/shadow/on | `iam_role(role_type='agent')`、`iam_agent_plugin`、`iam_session` | 改造 |
| 22 | `signup_policy.py` | 227 | 注册策略：邮箱/域名白名单优先于开放注册 | `iam_user` 创建策略、`iam_idp` | 保留（策略输入） |
| 23 | `retry_policy.py` | 60 | OAuth token 端点重试分类 | 无直接表 | 保留 |
| 24 | `business_data.py` | 264 | 占位账号「是否有业务数据」判定（三库四进程） | `iam_identity_lifecycle_event`（合并前置） | 保留（前置判定） |
| 25 | `account_existence.py` | 231 | 登录渠道账号存在性探测（Issue #5219 / #5297），返回 found/not_found/unknown | 无直接表（瞬态认证） | 保留（认证接缝） |
| 26 | `beta_apply_email.py` | 463 | 内测申请邮箱：本地留痕 + 建号/登录认领同步（Issue #4481） | `iam_user`（邮箱）、`iam_identity_lifecycle_event` | 改造（接入邮箱生命周期） |
| 27 | `client_ip.py` | 41 | 客户端 IP 解析，`TRUSTED_PROXY_IPS` 口径唯一实现 | 无直接表（认证接缝） | 保留（认证接缝） |
| 28 | `email_crypto.py` | 221 | 用户邮箱密文 + 盲索引编解码（Issue #7541），AES-256-GCM 信封与密钥环 | `iam_user.email`（若采用密文/盲索引，实现契约） | 保留（加密实现） |
| 29 | `beta_apply_verify.py` | 129 | 内测申请账号归属核验凭据（Issue #6300），无状态签名 + 短 TTL + 进程级单次作废 | 无直接表（认证接缝） | 保留（认证接缝） |

**总量**：29 个有效条目，10885 行（含 `dispatch_identity/` 包内 3 个文件）。基线无策略模型、角色信任、STS 会话缩权、多租户、审批与访问复核实现。

---

## B.1 `grape_account_db.py`

- **文件与规模**：`src/domains/mgmt/auth/grape_account_db.py`，2229 行。
- **实际职责**：`grape_accounts` + `external_identities` CRUD。Grape 账号表只存账号自身字段，第三方绑定关系存 `external_identities`；包含创建、OAuth 建号、密码校验/升级、邮箱/资料更新、token_version、占位邮箱判定、邮箱/用户名占用判定等。
- **关键符号**：`create_grape_account`、`create_grape_account_oauth`、`get_grape_account_by_id/username/email/identifier`、`verify_grape_account`、`update_password`、`set_password`、`update_email`、`update_last_login_at`、`get_token_version`、`increment_token_version`、`is_placeholder_email`、`is_email_registered`、`is_username_taken`。
- **涉及表**：`grape_accounts`、`external_identities`、`user_credentials`、`user_repos`、`audit_logs`。
- **IAM 映射**：`iam_user`（自然人投影）、`iam_idp`（第三方来源配置/映射）。
- **处置**：**改造（主数据源保留）**。不迁移账号主数据、密码哈希与账号状态；`iam_user` 只读投影。
- **差距**：
  1. `iam_user` 缺账号状态/密码哈希/token_version 字段（设计上不承接），需明确状态仍以本模块为准。
  2. 缺 `user_code` 映射约定（建议 `user_code = grape_accounts.id`）。
  3. 缺 OU/租户/IdP 归属字段的业务填充；`external_identities` 与 `iam_idp` 的 `idp_code` 映射未建立。
- **迁移动作**：P0 建立 `grape_accounts.id → iam_user.user_code` 映射与对账；P1 投影 `login_name/email/display_name/last_login_at`；账号停用/注销/合并事件转 `iam_identity_lifecycle_event`；禁止在 `iam_user` 写密码哈希。

## B.2 `identity_lifecycle.py`

- **文件与规模**：`src/domains/mgmt/auth/identity_lifecycle.py`，757 行。
- **实际职责**：`external_identities` 身份行生命周期服务。管理第三方身份行状态机（1=活跃、0=解绑、4=token 过期）；登录决策、解绑、换绑、票据都基于这套状态机做条件更新。包含墓碑账本 `TombstoneStore`、身份生命周期服务、默认仓储/UoW/加密/DB 访问适配。
- **关键符号**：`TombstoneStore`、`IdentityLifecycleService`、`is_void_external_id`、`void_external_id`、`_identity_meta`、`_default_repository/_default_uow/_default_cipher/_default_db_access`。
- **涉及表**：`external_identities`、`grape_accounts`、`grape_t_external_identity_tombstones`。
- **IAM 映射**：`iam_identity_lifecycle_event`。
- **处置**：**改造**。状态机保留；新增 IAM 生命周期事件台账与撤销驱动。
- **差距**：当前事件只体现在身份行状态与 metadata/墓碑，没有统一 `event_no/status/effective_at/before-after role_ids` 台账；生命周期事件不能驱动 IAM 绑定/会话撤销。
- **迁移动作**：身份行状态变化时写 `iam_identity_lifecycle_event`（`source=manual/idp`）；事件处理成功后更新 IAM 绑定、关闭会话、吊销凭证；保留墓碑账本作为历史兼容。

## B.3 `identity_unbind.py`

- **文件与规模**：`src/domains/mgmt/auth/identity_unbind.py`，207 行。
- **实际职责**：外部身份解绑，核心是把「至少保留一种登录方式」判据与解绑写入放进同一条条件 UPDATE，由数据库原子性裁决并发；包含目标快照、保留判据、MySQL/SQLite 语句构造与网关。
- **关键符号**：`UnbindTarget`、`KeepOnePredicate`、`MySqlKeepOnePredicate`、`AtomicUnbindStatement`、`SqliteUnbindStatement`、`MySqlUnbindStatement`、`IdentityUnbindGateway`、`statement_for_backend`。
- **涉及表**：`external_identities`、`grape_accounts`。
- **IAM 映射**：`iam_user`、`iam_idp`、`iam_identity_lifecycle_event`。
- **处置**：**改造**。保留原子条件更新语义；补充 IAM 生命周期事件与审计。
- **差距**：解绑未产出统一生命周期事件/审计；IAM 绑定与会话未联动撤销。
- **迁移动作**：解绑成功后写生命周期事件与审计；按主体关闭 IAM 会话/撤销绑定；保持单语句原子性，禁止拆成读写两次。

## B.4 `identity_email.py`

- **文件与规模**：`src/domains/mgmt/auth/identity_email.py`，112 行。
- **实际职责**：第三方邮箱归一，作为 OAuth 建号/登录决策的唯一判据来源。区分真实邮箱与 provider 私有/中转邮箱，避免占用邮箱唯一键与误触发「已注册」分支。
- **关键符号**：`ProviderEmailPolicy`。
- **涉及表**：无直接表；作用于 `grape_accounts.email` 与 OAuth 流程。
- **IAM 映射**：`iam_user.email`、`iam_idp.claim_mapping`。
- **处置**：**保留（应用规则）**。归一规则属于认证接缝；不新增 IAM 表。
- **差距**：IAM 断言属性映射无表承载；归一规则尚未声明为 `claim_mapping` 的消费方。
- **迁移动作**：在 `iam_idp.claim_mapping` 中声明 email 来源与归一策略；文档标注「provider noreply 邮箱不进入自然人主数据」；测试覆盖 OAuth 建号/登录二选一分支。

## B.5 `email_change.py`

- **文件与规模**：`src/domains/mgmt/auth/email_change.py`，439 行。
- **实际职责**：邮箱变更领域服务。值对象 `EmailFactor/EmailChangeRequest/EmailChangeCommand/EmailChangeResult/LimitPolicy`；端口 `AccountPort/VerificationPort/NotificationPort`；领域服务 `EmailChangeService.request_code()/commit()`；异常 `EmailChangeError`。路由只做捕获到 HTTPException 的映射。
- **关键符号**：`EmailFactor`、`EmailChangeRequest`、`EmailChangeCommand`、`EmailChangeResult`、`EmailChangeError`、`AccountPort`、`VerificationPort`、`NotificationPort`、`EmailChangePolicy`、`EmailChangeService`。
- **涉及表**：`grape_accounts`、`verification_codes`、`audit_logs`。
- **IAM 映射**：`iam_user.email`、`iam_identity_lifecycle_event`。
- **处置**：**改造**。保留领域分层；补充审批/风险事件与审计绑定。
- **差距**：缺审批与审计绑定；高价值邮箱变更没有风险事件/二次审批；IAM 侧没有对应生命周期事件。
- **迁移动作**：高危变更（无次要因子/管理员代改）挂 `iam_permission_request`/`iam_approval_record` 或风险事件；成功后写生命周期事件与审计；保持端口化，不直接摸外域表。

## B.6 `email_service.py`

- **文件与规模**：`src/domains/mgmt/auth/email_service.py`，360 行。
- **实际职责**：邮件发送服务，SMTP relay / Resend API / DEV 日志三模式自动选择；生产环境禁用固定验证码与 LOG_ONLY。
- **关键符号**：`EmailService`、`is_production_env`、`is_email_configured`、`get_email_service`、`get_dev_verification_code`、`is_dev_verification_code`。
- **涉及表**：无直接表。
- **IAM 映射**：无直接表；`iam_security_alert.notified_channels` 可声明通知通道。
- **处置**：**保留（外部通道）**。
- **差距**：与 IAM 数据模型解耦；告警通知未统一声明通道。
- **迁移动作**：作为验证码/告警通知通道接入；`notified_channels` 记录邮件/IM 通道；不进入 IAM 主数据模型。

## B.7 `verification.py`

- **文件与规模**：`src/domains/mgmt/auth/verification.py`，516 行。
- **实际职责**：验证码领域门面：限流策略（60s 间隔 / 3 次每 10 分钟 / IP 5 次每 10 分钟）、发送/校验编排、结构化错误码（CODE_NOT_FOUND/EXPIRED/USED/INVALID/STORE_FAILED）；保留对外 API 与历史私有助手名作为 patch 点。
- **关键符号**：`generate_code`、`send_code`、`verify_code`、`check_rate_limit`、`count_sends`、`_hash_code`、`_mark_used`、`_cleanup_expired`。
- **涉及表**：`verification_codes`。
- **IAM 映射**：无直接表（瞬态认证因子）。
- **处置**：**保留**。声明在 IAM 数据模型之外。
- **差距**：IAM 无验证码表；异常/滥用未接入统一告警。
- **迁移动作**：文档标注「验证码为认证接缝瞬态数据，不入 31 表」；异常发送/校验失败经 `iam_security_alert` 关联；不改变现有错误码。

## B.8 `verification_code.py`

- **文件与规模**：`src/domains/mgmt/auth/verification_code.py`，176 行。
- **实际职责**：验证码值对象：生成、HMAC 落库哈希、比对、UTC 时间换算；纯计算、零 IO、零 SQL。
- **关键符号**：`UtcTimestamp`、`VerificationCode`、`utc_str`、`parse_utc`、`now_str`、`expires_str`、`signing_secret`、`verify_secret`、`generate`。
- **涉及表**：无。
- **IAM 映射**：无。
- **处置**：**保留**。认证接缝内部实现。
- **差距**：无 IAM 建模需求。
- **迁移动作**：不迁移；保持 UTC/HMAC/密钥轮换语义。

## B.9 `verification_store.py`

- **文件与规模**：`src/domains/mgmt/auth/verification_store.py`，211 行。
- **实际职责**：`verification_codes` 表的唯一 SQL 落点；连接通过 `connection_provider` 注入，默认回退 `session_manager` 且惰性 import。
- **关键符号**：`VerificationStoreError`、`VerificationCodeStore`、`_default_connection`。
- **涉及表**：`verification_codes`。
- **IAM 映射**：无。
- **处置**：**保留**。
- **差距**：需标注「非 IAM 主数据」。
- **迁移动作**：保持唯一 SQL 落点；文档标注边界；不新增 IAM 表。

## B.10 `password.py`

- **文件与规模**：`src/domains/mgmt/auth/password.py`，153 行。
- **实际职责**：密码哈希工具：bcrypt(rounds=12) + SHA-256 预哈希 + 旧 SHA-256 兼容；超过 72 字节先 SHA-256 预哈希；密码强度检查。
- **关键符号**：`hash_password`、`verify_password`、`needs_upgrade`、`check_password_strength`、`_pre_hash`。
- **涉及表**：`grape_accounts.password_hash`。
- **IAM 映射**：`iam_user.password_expired_at`、`iam_user.mfa_enabled`（策略属性）。
- **处置**：**保留（凭据因子实现）**。密码哈希不进入 `iam_user`。
- **差距**：`iam_user` 无密码哈希/算法版本字段；设计上不新增。
- **迁移动作**：明确边界：密码存储仍在 grape-account；IAM 只使用密码失效时间与 MFA 策略属性；登录校验与透明升级不变。

## B.11 `login_throttle.py`

- **文件与规模**：`src/domains/mgmt/auth/login_throttle.py`，260 行。
- **实际职责**：登录失败限流：账号维度 5 次锁定 15 分钟、IP 维度 20 次锁定 15 分钟；锁定时长独立于统计窗口；支持 OAuth 速率限制。
- **关键符号**：`record_failure`、`get_failure_count`、`get_ip_failure_count`、`check_throttle`、`clear_failures`、`is_account_locked`、`check_oauth_rate_limit`。
- **涉及表**：`login_failures`（运行态）。
- **IAM 映射**：`iam_security_alert`（abnormal_login）。
- **处置**：**改造**。限流状态保留运行态；补异常登录告警出口。
- **差距**：限流状态无 IAM 表；异常登录未统一告警；与 `iam_security_alert` 无联动。
- **迁移动作**：锁定/异常阈值触发 `iam_security_alert`（`alert_type=abnormal_login`）；保留现有锁定逻辑与时长；不在 IAM 表存运行态计数。

## B.12 `providers.py`

- **文件与规模**：`src/domains/mgmt/auth/providers.py`，971 行。
- **实际职责**：第三方 Provider 注册表 + 统一 OAuth 流程；配置文件 → meta 表 → 内存缓存；标准 OAuth 平台配置化接入，非标准平台通过子类扩展；PKCE、state、授权 URL、token 交换、用户信息、渠道启用判定。
- **关键符号**：`builtin_channels`、`get_provider`、`is_channel_enabled`、`list_providers`、`providers_catalog`、`generate_pkce`、`save_oauth_state`、`validate_oauth_state`、`build_auth_url`、`exchange_token`、`get_user_info`、`get_client_credentials`。
- **涉及表**：`grape_t_oauth_channels`、provider meta 表/配置。
- **IAM 映射**：`iam_idp`。
- **处置**：**改造**。Provider 配置与 `iam_idp` 建立 `idp_code` 映射，避免双份身份源配置。
- **差距**：现有 provider 配置/meta 与 `iam_idp` 字段（protocol/issuer/sso_url/metadata_text/claim_mapping）未对齐；可能出现双份配置漂移。
- **迁移动作**：P1 建立映射并双读；`iam_idp` 只作为 IAM 统一视图，短期不强制迁移全部配置；`claim_mapping` 承接属性映射；认证流程仍走现有实现。

## B.13 `credential_resolver.py`

- **文件与规模**：`src/domains/mgmt/auth/credential_resolver.py`，279 行。
- **实际职责**：凭据读侧单点解析器（带原因码 + 来源日志）。读取 mgmt/insight 域内数据（rc 行 / meta / external_identities），经 mgmt.auth 暴露给 repos host / POST /api/issues / a2a 三入口；HTTP 状态提取留在 domain 侧。
- **关键符号**：`CredentialResolution`、`resolve_credential_detailed`、`_probe_credential_token`。
- **涉及表**：`external_identities`、`grape_t_repo_credentials`、`user_credentials`、`audit_logs`。
- **IAM 映射**：`iam_credential`。
- **处置**：**改造**。保留唯一读路径；按 `credential_id/status` 查询 IAM 元数据。
- **差距**：`iam_credential` 只存元数据不存明文；解析器与 IAM 元数据的查询契约未建立；来源日志与 IAM 审计需统一。
- **迁移动作**：解析器继续作为唯一读路径；P3 将凭证元数据投影到 `iam_credential`；解析失败/吊销按 fail-closed；不把明文塞入 IAM 表。

## B.14 `credential_source.py`

- **文件与规模**：`src/domains/mgmt/auth/credential_source.py`，229 行。
- **实际职责**：渠道凭据源抽象，唯一取 `client_id + client_secret` 入口；真源是 `grape_t_oauth_channels` 加密列；同源成对取，meta 只作历史读取窗口；解密失败显式错误 + 告警，不回落 meta。
- **关键符号**：`CredentialDecryptError`、`Credential`、`CredentialSource`、`TableCredentialSource`、`MetaCredentialSource`、`ProviderCredentialSource`、`alert_decrypt_failed`。
- **涉及表**：`grape_t_oauth_channels`、`audit_logs`。
- **IAM 映射**：`iam_credential`（元数据）/ vault（明文）。
- **处置**：**保留**。OAuth client 凭据归 vault 边界，不塞进 `iam_credential`。
- **差距**：IAM 模型无 OAuth client 凭据类型；需要明确归类。
- **迁移动作**：文档明确：渠道 client 凭据属于认证接缝，不属于 IAM 凭证生命周期；`iam_credential` 只覆盖主体/角色凭证（sts/ak）；解密失败告警接入统一告警。

## B.15 `credential_cell.py`

- **文件与规模**：`src/domains/mgmt/auth/credential_cell.py`，215 行。
- **实际职责**：OV 凭据格子（user_id×org 维度管理端凭据配置）；明文只落 vault，格子行只存 vault_ref；吊销 = 格子行 + vault 行同事务删除 + 吊销台账；按 user_id 隔离；组织管理员可配/撤。
- **关键符号**：`put_cell`、`revoke_cell`、`has_revoked_cell`、`resolve_cell`、`list_cells`、`is_cell_managed_credential`。
- **涉及表**：`grape_t_ov_credential_cells`、`grape_t_ov_credential_cell_revocations`、`grape_t_plugin_credential_vault`、`user_credentials`。
- **IAM 映射**：`iam_credential`、`iam_binding_scope`。
- **处置**：**改造**。`iam_credential` 无 org 维度，用 `iam_binding_scope` 表达 org 隔离。
- **差距**：`iam_credential` 只有 `tenant_id`，无 org 维度；格子吊销台账与 IAM 吊销原因未对齐。
- **迁移动作**：P3 将格子元数据投影到 `iam_credential`，org 归属用 `iam_binding_scope(scope_level='org', scope_id=org_id)` 或独立作用域表达；吊销原因/台账映射到 IAM 审计；明文仍在 vault。

## B.16 `credential_crypto.py`

- **文件与规模**：`src/domains/mgmt/auth/credential_crypto.py`，616 行。
- **实际职责**：第三方凭据加密/解密（D10）；AES-256-GCM 认证加密；密钥从环境变量读取；支持密钥轮换；密文格式 `{key_id}:{nonce_b64}:{ciphertext_b64}`。
- **关键符号**：`UnknownKeyError`、`encrypt`、`decrypt`、`is_ciphertext`、`_load_keys`、`_get_current_key`、`_get_key_by_id`。
- **涉及表**：无直接表（加密实现）。
- **IAM 映射**：无直接表；为 vault/凭据元数据提供加密能力。
- **处置**：**保留**。加密层留实现侧，IAM 不建模。
- **差距**：`iam_credential` 无 key_id/轮换元数据；设计上不新增字段。
- **迁移动作**：文档标注「加密与轮换元数据不进入 IAM 模型」；`key_id` 保留在密文格式中；轮换事件可写审计/告警，不写 IAM 凭证表。

## B.17 `vault.py`

- **文件与规模**：`src/domains/mgmt/auth/vault.py`，92 行。
- **实际职责**：统一凭据库，全系统唯一持明文处（Issue #1082 真本单存）；明文只在 `grape_t_plugin_credential_vault.secret`；其他位置只出现 `vault://cred/<ref>` 句柄；ref 稳定；换出仅供执行时刻。
- **关键符号**：`CredentialVault`、`is_credential_name`、`handle_to_ref`、`is_handle`。
- **涉及表**：`grape_t_plugin_credential_vault`。
- **IAM 映射**：`iam_credential`（元数据与句柄关联）。
- **处置**：**保留（明文唯一处）**。强约束：`iam_*` 不得存明文。
- **差距**：`iam_credential` 设计无 vault ref 字段；通过 `credential_id` 作为逻辑句柄关联。
- **迁移动作**：P3 建立 `credential_id ↔ vault ref` 映射；IAM 仅存元数据；任何明文写入 `iam_credential` 视为违规并阻断；轮换/吊销联动 vault。

## B.18 `audit.py`

- **文件与规模**：`src/domains/mgmt/auth/audit.py`，664 行。
- **实际职责**：append-only 审计日志 + 哈希链；每条记录前一条哈希；自增 `seq` 保证顺序；数据库行锁保证并发安全；不记录密码/验证码等敏感信息；提供事件白名单、脱敏、组织审计查询。
- **关键符号**：`EVENT_TYPES`、`log_audit`、`mask_email`、`mask_identifier`、`mask_detail`、`query_org_audit`、`_get_last_hash`、`_next_seq`。
- **涉及表**：`audit_logs`（`seq/event_type/user_id/operator_id/ip/detail/prev_hash/curr_hash/created_at`）。
- **IAM 映射**：`iam_audit_log`。
- **处置**：**改造（并入统一审计）**。保留现有哈希链为真源；`iam_audit_log` 作为统一查询/归档投影。
- **差距**：`iam_audit_log` 缺哈希链/前序哈希字段；事件类型/主体模型与 IAM 主体类型不一致；统一查询与现有链未打通。
- **迁移动作**：P3 双写/投影：`iam_audit_log.raw_event` 携带 `seq/prev_hash/curr_hash`；事件类型映射；链校验继续以 `audit_logs` 为准；后续如需合并，单独提案补列，不在本文改 DDL。

## B.19 `auth_guards.py`

- **文件与规模**：`src/domains/mgmt/auth/auth_guards.py`，381 行。
- **实际职责**：OAuth 流程与账号生命周期守卫组件；路由只做参数整形与调用；包含 state 存储、登录限流策略、登录方式策略、解绑守卫、注销级联、渠道启用门。
- **关键符号**：`OAuthStateStore`、`LoginThrottlePolicy`、`LoginMethodPolicy`、`UnbindGuard`、`AccountDeactivationCascade`、`ChannelGate`。
- **涉及表**：`grape_accounts`、`external_identities`（mgmt 自有表）。
- **IAM 映射**：判定层 PEP（无直接表）。
- **处置**：**改造（PEP 适配层）**。流程控制保留；授权判定收敛到唯一 decide。
- **差距**：现状手写守卫与授权分支分散；未接入统一判定/审计；生命周期守卫与 IAM 事件未联动。
- **迁移动作**：输出「守卫 → PEP」清单；`LoginThrottlePolicy` 与 `iam_security_alert` 联动；`UnbindGuard`/`AccountDeactivationCascade` 写生命周期事件；授权判断改调 decide；不改变登录外部行为。

## B.20 `repo_roles.py`

- **文件与规模**：`src/domains/mgmt/auth/repo_roles.py`，183 行。
- **实际职责**：仓库角色校验（Issue #393）：判定当前用户在指定仓库是否为 admin，以平台真实角色为准，实时查 VCS collaborator permission；GitCode access_level >=50 或 permission=admin 或 owner；GitHub role_name/permission=admin 或 owner；任何查询失败按 fail-closed。
- **关键符号**：`is_repo_admin`、`get_repo_admin_identity`、`_check_gitcode_admin`、`_check_github_admin`、`_get_platform_login`、`_is_admin_permission`。
- **涉及表**：`external_identities`、`grape_accounts`、`user_repos`（本地缓存），外部 VCS API。
- **IAM 映射**：`iam_repository`、`iam_repo_member`、`iam_repo_group_member`。
- **处置**：**改造**。VCS 事实降为同步校准；IAM 仓库成员为判定来源。
- **差距**：本地缓存/实时 VCS 与 `iam_repo_member` 三源并存；无 `source/inherited_from_id` 语义；跨组织/分组继承未表达。
- **迁移动作**：P4 建立仓库/成员同步任务，写入 `iam_repo_member`/`iam_repo_group_member`；`repo_roles.py` 改为读 IAM + 校准 VCS；同步失败 fail-closed；保留 admin 口径（Owner/Admin）与错误映射。

## B.21 `dispatch_identity/`

- **文件与规模**：`src/domains/mgmt/auth/dispatch_identity/`，包内 `__init__.py` 8 行、`models.py` 66 行、`service.py` 125 行，共 199 行。
- **实际职责**：派发身份领域包：值对象/枚举 + ORM 读账号 + 短 TTL 缓存 + off/shadow/on 开关。`mode=off` 不进解析/不查库；默认 on；shadow 可观察；同账号一分钟内只查一次库；异常返回空身份不打断派发。
- **关键符号**：`DispatchMode`、`IdentitySource`、`DispatchIdentity`、`current_mode`、`resolve_identity`、`dispatch_identity`、`user_id_is_valid`、`_account_id_by_username`、`_cache_ttl`。
- **涉及表**：不直接写表；通过 ORM 读账号（`grape_accounts`）。
- **IAM 映射**：`iam_role(role_type='agent')`、`iam_agent_plugin`、`iam_session`。
- **处置**：**改造**。保留 off/shadow/on 与缓存；增加 IAM 角色/会话映射。
- **差距**：Agent 派发身份无独立 IAM 表；插件工具授权未与 IAM 角色关联；会话上下文未进入判定。
- **迁移动作**：P2/P3 将 Agent 身份映射到 `iam_role(role_type='agent')` + `iam_session`；`iam_agent_plugin.allowed_tools` 作为工具白名单；保留 off/shadow 回滚；异常仍不阻断派发，但授权动作按 fail-closed。

## B.22 `signup_policy.py`

- **文件与规模**：`src/domains/mgmt/auth/signup_policy.py`，227 行。
- **实际职责**：注册策略判定：邮箱白名单 > 域名白名单 > 开放注册开关；白名单非空时开关不影响结果；注册白名单与 OAuth 登录白名单独立；含 beta 资格判定。
- **关键符号**：`check_signup_allowed`、`check_oauth_signup_allowed`、`_signup_whitelist_match`、`check_beta_eligibility`、`is_beta_whitelisted_user`、`_get_whitelist_emails`、`_get_whitelist_domains`。
- **涉及表**：`signup_whitelist`、`login_whitelist`。
- **IAM 映射**：`iam_user`（创建策略）、`iam_idp`。
- **处置**：**保留（策略输入）**。31 表无白名单表，继续留在配置/运行态。
- **差距**：IAM 无注册白名单表；策略输入未在 IAM 设计中显式声明。
- **迁移动作**：文档声明其为注册策略输入，不进入 31 表；评审是否二期建模；登录白名单与注册白名单保持独立。

## B.23 `retry_policy.py`

- **文件与规模**：`src/domains/mgmt/auth/retry_policy.py`，60 行。
- **实际职责**：OAuth token 端点重试策略：瞬时失败（超时/连接/5xx）重试；确定性失败（4xx：invalid_client/redirect_uri_mismatch/invalid_grant）立即返回，避免重复出示已用 code 导致用户登出。
- **关键符号**：`RetryPolicy`。
- **涉及表**：无。
- **IAM 映射**：无直接表。
- **处置**：**保留**。韧性实现，不入 IAM 数据模型。
- **差距**：无 IAM 建模需求。
- **迁移动作**：不迁移；保持瞬时/确定性分类与错误语义。

## B.24 `business_data.py`

- **文件与规模**：`src/domains/mgmt/auth/business_data.py`，264 行。
- **实际职责**：占位账号「是否有业务数据」判定（三库四进程合规实现）：本域表用调用方游标读；外域表只走 runtime 域 public 具名读原语；避免外域表 1146 被当成「有数据」导致占位账号合并永久失效。
- **关键符号**：`BusinessTableSpec`、`TableReadFailure`、`BusinessDataVerdict`、`BusinessDataProbe`、`legacy_table_tuples`、`classify_read_error`。
- **涉及表**：mgmt 自有表 + runtime 域 `agent_tasks`/`chat_conversations`/`chat_agent_session`/`issue`（通过 public 原语）。
- **IAM 映射**：`iam_identity_lifecycle_event`（合并前置）。
- **处置**：**保留（前置判定）**。作为生命周期/合并前置条件。
- **差距**：占位账号合并/退役无 IAM 事件台账；与 IAM 生命周期未联动。
- **迁移动作**：账号合并/退役前继续用本模块判定；判定结果作为 `iam_identity_lifecycle_event` 的输入/备注；与 `docs/weekly-11/user-accounts-retirement-design.md` 对齐；不跨域直连。

## B.25 `account_existence.py`

- **文件与规模**：`src/domains/mgmt/auth/account_existence.py`，231 行。
- **实际职责**：登录渠道账号存在性探测的唯一实现（Issue #5219 / #5297）。把底层实现从 `providers.py` 收口到独立模块，`providers` 仅保留同名属性兼容转发，避免同名异型静默合并；契约统一为 dict `{status: found|not_found|unknown, verified, http_status, reason}`；叠加 `org_existence_url` 组织命名空间补探与「表卡缺键回落文件卡」。匿名只读、短超时，失败 fail-open：只认「明确不存在」（404/410 或 200+NOT_EXIST），其余（429/超时/5xx/无端点）一律 `unknown`。
- **关键符号**：`check_login_exists`、`existence_url`、`whitelist_verify_enabled`、`whitelist_verify_timeout`、`mask_login_name`、`_provider_config`、`_builtin_channel`、`_probe_existence`。
- **涉及表**：`grape_t_oauth_channels`（运行时渠道配置）；无 IAM 表。
- **IAM 映射**：无直接表（认证接缝的匿名只读探测）。
- **处置**：**保留（认证接缝）**。存在性判定属于登录/白名单运行时能力，不进入 31 表。
- **差距**：探测结果与 IAM 主体状态（停用/退役）无联动；未接入统一审计；`providers.py` 兼容转发属过渡形态。
- **迁移动作**：文档标注其为认证接缝实现，不迁移；结果只服务白名单写入闸 / 内测申请闸 / check-account；不写 IAM 表；失败保持 fail-open，不因第三方抖动阻断真实用户。

## B.26 `beta_apply_email.py`

- **文件与规模**：`src/domains/mgmt/auth/beta_apply_email.py`，463 行。
- **实际职责**：内测申请邮箱本地留痕 + 建号/登录认领同步（Issue #4481）。`record_application` 写 `grape_t_beta_apply_email`（仅 `email_verified=1` 允许进入自动绑定）；`sync_beta_apply_email` 在 OAuth 建号/登录成功后按 `(account_type, account_name_key=lower(external_login))` 找 30 天内最新未消费已验证记录，并先过所有权闸：平台未回传邮箱 → 保持 `pending` 不绑定；回传邮箱不一致 → `conflict(reason=oauth_email_mismatch)` 且不改写账号邮箱；通过后按账号现状收敛为 `synced`/`conflict`；`get_beta_apply_email_status` 供 `/auth/me`。约束：同步 fail-safe 不阻断登录、PII 只存邮箱与关联键不存验证码明文、30 天 TTL 用查询条件表达、表的唯一 SQL 落点在模块内。
- **关键符号**：`TABLE`、`record_application`、`find_claimable`、`find_latest`、`mark_status`、`get_record`、`get_beta_apply_email_status`、`sync_beta_apply_email`、`_sync_beta_apply_email_impl`、`_audit`、`_hash_email`、`_encrypt_email`、`_decrypt_email`、`email_crypto_ready`。
- **涉及表**：`grape_t_beta_apply_email`、`grape_accounts`、`verification_codes`、`audit_logs`。
- **IAM 映射**：`iam_user`（`email`/`email_source`/`email_verified` 等邮箱属性）、`iam_identity_lifecycle_event`（邮箱认领/冲突事件）。
- **处置**：**改造**。保留本地台账与所有权闸；将邮箱认领/冲突/失败纳入 IAM 生命周期事件与统一审计。
- **差距**：申请邮箱台账不在 31 表中；邮箱认领/冲突未映射为 IAM 生命周期事件；审计未与 `iam_audit_log` 对齐；邮箱属性真源仍分散。
- **迁移动作**：保留本地台账与所有权闸；认领/冲突/失败写 `iam_identity_lifecycle_event` 或 `iam_audit_log`；邮箱属性仍以 `grape_accounts` 为真源，`iam_user` 只读投影；不双写密码/账号状态；不改 OAuth 登录外部行为。

## B.27 `client_ip.py`

- **文件与规模**：`src/domains/mgmt/auth/client_ip.py`，41 行。
- **实际职责**：客户端 IP 解析（`TRUSTED_PROXY_IPS` 口径的唯一实现，Issue #4481 复审 PR #2378）。`X-Forwarded-For` 只在 socket 对端落在 `TRUSTED_PROXY_IPS` 内时才被采信（取首段），否则一律用 socket 对端地址；匿名内测申请入口与账号体系（登录/验证码/审计）共用本函数，保证限流归属不因入口不同而分裂。
- **关键符号**：`TRUSTED_PROXY_ENV`、`trusted_proxies`、`get_client_ip`。
- **涉及表**：无直接表。
- **IAM 映射**：无直接表（认证接缝/限流与审计的输入）。
- **处置**：**保留（认证接缝）**。IP 解析是登录/限流/审计的公共输入，不进入 31 表。
- **差距**：属认证接缝公共能力，无 IAM 建模需求；IAM 审计/告警记录 `source_ip` 时依赖统一口径。
- **迁移动作**：文档标注其为认证接缝唯一 IP 口径，不迁移；`iam_audit_log`/`iam_security_alert` 的 `source_ip` 复用同一口径，避免多份信任策略漂移。

## B.28 `email_crypto.py`

- **文件与规模**：`src/domains/mgmt/auth/email_crypto.py`，221 行。
- **实际职责**：用户邮箱密文 + 盲索引编解码（Issue #7541）：`normalize`（trim+小写）、`is_valid_shape`、`blind_index`（HMAC-SHA256 确定性盲索引）、AES-256-GCM 信封加密（`e1:<kid>:<base64>`）与密钥环 `GRAPE_DB_CRYPTO_KEYS_JSON`；明文只在入口与发信投递点出现，其余模块用盲索引判重、脱敏值展示。
- **关键符号**：`EMAIL_PURPOSE`、`normalize`、`is_valid_shape`、`blind_index`、`ENVELOPE`、`encrypt_email`/`decrypt_email` 类编解码入口。
- **涉及表**：`grape_accounts`、`verification_codes`、`grape_t_beta_apply_email` 等邮箱列的密文与盲索引列。
- **IAM 映射**：无直接表（PII 加密实现）；若 `iam_user.email` 落库需密文/盲索引，复用同一实现而不新增 IAM 表。
- **处置**：**保留（加密实现）**。加密/盲索引属于实现层，不进入 31 表。
- **差距**：`iam_user.email` 设计为单列，未区分密文与盲索引；若需按 PII 规则存储，应在实现单裁定列形态，不在本文改 DDL。
- **迁移动作**：文档标注邮箱加密/盲索引实现边界；`iam_user.email` 投影以 `grape_accounts` 真源为准，不双写；不新增 IAM 表。

## B.29 `beta_apply_verify.py`

- **文件与规模**：`src/domains/mgmt/auth/beta_apply_verify.py`，129 行。
- **实际职责**：内测申请账号归属核验凭据（Issue #6300 A/C 档）：申请页经第三方 OAuth 只取身份后签发一次性短时核验凭据（base64(payload).hmac，无状态、四主控同密钥可验签）；提交时验签并核对渠道与账号名一致；TTL 10 分钟，单次性作废表为进程级内存，配合提交频率闸与审计。
- **关键符号**：`VERIFY_CREDENTIAL_TTL_S`、`issue_verify_credential`、`verify_credential`。
- **涉及表**：无直接表（无状态签名凭据与进程级内存作废表）。
- **IAM 映射**：无直接表（认证接缝的账号归属核验凭据）。
- **处置**：**保留（认证接缝）**。核验凭据是登录/申请接缝的瞬态证据，不进入 31 表。
- **差距**：核验凭据无持久化台账；单次性作废为进程级内存，跨台重放面依赖 TTL + 频率闸 + 审计；与 `iam_user` 归属核验无统一事件映射。
- **迁移动作**：文档标注其为认证接缝实现，不迁移；归属核验通过/冲突结果可写 `iam_identity_lifecycle_event` 或统一审计；不写 IAM 主数据表。

---

## 现状总体结论

1. **能力缺口**：29 个条目全部属于身份/登录/凭据/审计/仓库角色/派发身份面；没有策略模型、角色信任、STS 会话缩权、多租户、审批与访问复核实现。
2. **可对接表**：31 张 `iam_*` 中约 6–8 张能与现状直接对接（user/idp/credential/session 概念、audit、repo 授权），其余为净新增能力。
3. **主数据原则**：迁移必须以 grape-account 为自然人主数据源，不双写自然人主数据与密码；`iam_user` 只做投影与 IAM 专有属性。
4. **凭据原则**：vault 仍是明文唯一处；`iam_credential` 只存元数据；OAuth client 凭据归认证接缝/vault，不塞进 IAM 凭证表。
5. **审计原则**：现有 `audit_logs` 哈希链为真源；`iam_audit_log` 是统一查询/归档投影；不拆链、不双链。
6. **仓库授权原则**：VCS collaborator 是外部事实与校准输入，不是判定真源；IAM 仓库成员表为判定来源；同步失败 fail-closed。
7. **迁移原则**：先读后写、只增不减、每阶段可回滚、全程对账；具体阶段见主文档 §8.4 与 §10。