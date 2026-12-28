# Grape IAM 架构设计

> 文档版本：v1.0（对应 Issue #4441 Spec v2）
> 目标分支：`arch-weekly-11-yaw`
> 基线提交：`17dc946cc40d573754977adcc724b54088be9f97`
> 关联单据：Issue #4441（Spec v2 评论 `203926760`、修订说明 `203926781`）
> 交付边界：仅架构设计；不落建表 DDL、不修改运行代码、不产出迁移脚本。
> 事实源：Issue #4415 / #4424 / #4283，`docs/weekly-11/` 实际文件，以及基线分支上可核验代码路径。

---

## 1. 摘要

### 1.1 问题与目标

Grape 当前在基线 `arch-weekly-11-yaw` 上已有一套账号与身份面实现（`src/domains/mgmt/auth/` 共 29 个有效条目，另有空 `__init__.py`），覆盖注册登录、OAuth/SSO、邮箱验证、凭据解析、登录限流、审计、仓库角色校验与派发身份等能力；但**没有**统一的主体模型、策略模型、角色信任、STS 会话缩权、多租户隔离与权限治理面。既有授权体系仍以设计单据和评审结论存在（Issue #4415 的 FR-1～FR-6、Issue #4424 的 FR-7～FR-12、Issue #4283 的目标与约束），对应实现不在基线分支上。

本文以阿里云 IAM/RAM 为参考架构，以用户提供的 31 张 `iam_*` 库表为**逻辑数据模型基线**，以 grape-account 为**现状基线与迁移输入**，重新设计一套覆盖「主体—归属—权限—凭据—会话—治理」全链路的统一 IAM 架构，供架构评审、后续实现与安全合规复核使用。

### 1.2 方案一览

```
认证接缝（OIDC/SAML） → 主体解析（user/group/role/service/agent/plugin）
        │
        ├─ 归属：tenant → account → OU 祖先链 → repo/group/云资源
        ├─ 信任：AssumeRole 信任策略（principal + condition）
        ├─ 边界：SCP（账号/OU 边界，只收窄不放大）
        ├─ 授权：identity 策略 + resource 策略（deny-overrides）
        ├─ 会话：session 策略快照（只收窄）+ 凭证生命周期
        └─ 治理：审批、审计、巡检、告警、访问复核、权限快照
                              │
                              ▼
                 唯一 decide 入口（三态输出 + 稳定错误码）
                              │
                              ▼
          PEP 适配层：登录守卫、仓库角色、派发身份、路由守卫
```

核心结论：

1. **参考而非照搬**：阿里云 IAM 的「账号—目录—主体—策略—信任—会话」作为骨架；SCP 生态、跨云资源编排等无消费场景的能力不照搬。
2. **31 张表全部保留为逻辑模型基线**：按 11 个分域逐表给出职责、消费方、关键关系与扩展点；不自行缩减、不擅自淘汰。
3. **grape-account 是唯一自然人主数据源**：`iam_user` 只做 IAM 域内投影与映射，不双写自然人主数据。
4. **唯一 decide 入口保留并扩展输入面**：外部三态不变，内部新增 `indeterminate` 原因并统一映射 deny；禁止路由内联判定。
5. **严格等值 scope 升级为层级继承是唯一实质性破坏性变更**：以「双读期 + level-0 等值保留 + ENFORCE on/off 对拍」控制风险。
6. **分阶段落地**：P1 账号与主体底座、P2 策略与判定接入、P3 凭证会话与治理、P4 多租户与仓库/资源授权深化。

### 1.3 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 设计基调 | 收敛沿用既有结论 / 以阿里云 IAM 重设计 | **重设计，既有单据仅作输入与差异对照** | 用户明确要求「重新设计一套合理的方案」；既有代码锚点不在基线 |
| 数据模型 | 自拟 / 用户 31 张 DDL | **用户 31 张 DDL 为逻辑模型基线，逐表保留** | 用户原始要求明确；缩减基线未获授权 |
| 身份主体 | 新建用户体系 / 复用 grape-account | **复用 grape-account 为主数据源，`iam_user` 为映射投影** | 避免自然人主数据双写与身份分裂；迁移成本最低 |
| 参考架构 | 概念条目 / 完整参考架构 | **完整参考架构**（管理/成员账号、OU、五类策略、信任、AssumeRole/STS、多租户） | 覆盖全链路，支撑后续落地 |
| 判定语义 | 原样沿用 / 逐条重新论证 | **逐条给出沿用/变更结论、理由、迁移影响** | 重新设计基调下不以「两期结论」作为不可改依据 |
| 作用域 | 严格等值 / 层级继承 | **层级继承（org/repo/user + OU 祖先链 + 仓库分组）** | 31 张表的 OU 与分组能力必须生效；否则模型名存实亡 |
| 交付形式 | 文档 + 落码 / 仅设计文档 | **仅设计文档** | 需求边界明确；落表/改码评审后另开实现单 |

---

## 2. 事实源与核验

### 2.1 可定位事实源

| 来源 | 位置 | 本文用法 | 核验方式 |
|------|------|----------|----------|
| 统一授权体系需求 v2 | Issue #4415 正文（FR-1～FR-6、N-01～N-14、CON/NFR/NOS） | 判定语义、错误码、治理面、审计面、复核面、3库5进程约束的语义来源 | `grape git-repo issues get --number 4415` |
| v3 评审与补齐设计 | Issue #4424 正文（FR-7～FR-12、OPEN-5/6/7） | PIP、JIT/break-glass、SoD、权限使用分析、解释面、可测性输入 | `grape git-repo issues get --number 4424` |
| 权限体系原始需求 | Issue #4283 正文 | ABAC、3库5进程、契约调用、组织授权与撤销的目标输入 | `grape git-repo issues get --number 4283` |
| 身份/授权相关设计与需求 | `docs/weekly-11/` 实际文件 | 现状约束与迁移输入（派发身份、会话作用域场景策略、git 凭据平面、邮箱验证、登录白名单、OAuth 重授权/UserInfo、账号退役、评审补强、跨域访问通道） | 基线分支实际文件存在性核验 |
| 账号与身份实现 | `src/domains/mgmt/auth/`（29 个有效条目） | 现状映射与差距清单 | 基线分支实测：文件清单、模块 docstring、关键符号 |
| 登录/OAuth 路由 | `src/domains/mgmt/routes/grape_auth.py` | 认证接缝与 PEP 现状 | 基线分支实存 |
| 账号/身份/审计/验证码表结构 | `src/domains/mgmt/schema_ddl.py`、`src/domains/mgmt/user/db.py`、`src/api/db_setup.py` | 迁移输入与表映射 | 基线分支实存 |
| 组织与仓库成员结构 | `src/domains/mgmt/schema_ddl.py`（`organization`、`org_member`）、`src/domains/mgmt/user/db.py`（`user_repos`） | 组织、仓库授权映射 | 基线分支实存 |

`docs/weekly-11/` 中与身份/授权直接相关的文件包括：`dispatch-identity-design.md`、`dispatch-identity-requirements.md`、`email-verification-design.md`、`email-verification-requirements.md`、`login-whitelist-design.md`、`login-whitelist-requirements.md`、`oauth-reauth-token-refresh-design.md`、`oauth-reauth-token-refresh-requirements.md`、`oauth-userinfo-endpoint-design.md`、`oauth-userinfo-endpoint-requirements.md`、`session-scope-scene-policy-design.md`、`session-scope-scene-policy-requirements.md`、`git-credential-token-plane-requirements.md`、`git-credential-token-plane-revision.md`、`user-accounts-retirement-design.md`、`user-accounts-retirement-requirements.md`、`review-hardening-design.md`、`review-hardening-requirements.md`、`cross-domain-access-channel-analysis.md`。

### 2.2 已排除的失真来源

| 失真项 | 核验结果 | 本文处理 |
|--------|----------|----------|
| v1 引用的既有授权设计文档路径 | 该路径在 `weekly-13`、`arch-weekly-11-yaw`、`main` 均不存在 | 不引用；既有设计只以 Issue #4415/#4424/#4283 单据号为语义来源 |
| 既有判定实现代码锚点 | 相关 `authz` 模块与契约文件不在基线三分支上 | 不作为基线实现引用；判定语义只引用 Issue #4415 FR-1 的结论，并明确「基线未合入」 |
| 未合入基线的设计分支代码 | 属于设计/特性分支，不属于 `arch-weekly-11-yaw` | 仅在迁移影响中提示「落地前需先合入」，本文不提供其路径作为证据 |

### 2.3 基线现状核验

| 项 | 核验结果 |
|----|----------|
| 目标分支 | `arch-weekly-11-yaw`，提交 `17dc946cc40d573754977adcc724b54088be9f97` |
| `src/domains/mgmt/auth/` | 29 个有效条目 + 空 `__init__.py`；`dispatch_identity/` 含 `__init__.py`、`models.py`、`service.py`，按 1 个条目计 |
| 现有策略/信任/STS 实现 | 基线无统一策略模型、角色信任、STS 会话缩权、多租户、审批与访问复核实现 |
| 现有审计 | `audit.py` 使用 `audit_logs` 的 `seq` + `prev_hash` + `curr_hash` 哈希链；31 张 `iam_*` 中的 `iam_audit_log` 不含哈希链字段 |
| 现有凭据 | `vault.py` 是全系统唯一持明文处；`credential_resolver.py` 是凭据读侧单点；`iam_credential` 只设计为元数据 |
| 组织/仓库 | `organization`/`org_member`、`user_repos`、`managed_repos` 与 VCS collaborator 事实并存 |
| 文档路径 | `docs/weekly-11/` 实际存在；v1 引用的 404 路径不进入本文引用 |

---

## 3. 范围

### 3.1 In Scope

1. 阿里云 IAM → Grape 的概念映射与取舍：管理/成员账号、OU 资源目录、五类策略（scp/identity/resource/trust/session）、信任策略、AssumeRole/STS、会话缩权、多租户隔离。
2. 目标分层架构与组件边界：认证接缝、账号与租户、主体与角色、授权判定、凭证与会话、审批与治理、仓库与资源授权。
3. 31 张 `iam_*` 表的逻辑数据模型分域：主键/唯一键/索引、关键关系、扩展点、冗余字段裁定、`tenant_id` 隔离语义。
4. 现状映射：`src/domains/mgmt/auth/` 全部 29 个有效条目 ↔ `iam_*` 组件/表的复用、改造、保留、废弃结论与差距清单。
5. 「重新设计」与既有判定语义（deny-overrides、三态、严格等值 scope、fail-closed、唯一 decide 入口）的逐条差异、理由、迁移影响。
6. 分阶段落地计划与风险：扩展性、多租户隔离、判定性能、审计成本、迁移兼容。

### 3.2 Out of Scope

- 不落地建表 DDL、不修改运行代码、不产出迁移脚本；如需落表/改码，评审后另开实现单。
- 不覆盖任务执行、版本发布、看板告警等其它域职责。
- 不把阿里云 IAM 在 Grape 无消费场景的能力（完整 SCP 生态、跨云资源编排、RAM 全量 API）照搬进设计。
- 不重新定义既有登录协议、JWT/令牌外部行为；如确需变化，必须提供 ENFORCE on/off 双跑对拍与回滚方案。

### 3.3 约束

1. 31 张表逐表保留，字段、主键、唯一键、索引与用户 DDL 一致，不擅自增删。
2. 自然人主数据以 grape-account 为准，`iam_user` 不承接密码哈希与账号状态主数据。
3. 基线未合入的判定实现不得被当作现状事实；只能以单据语义作为差异对照。
4. 所有引用必须可定位：Issue 单据号、`docs/weekly-11/` 实际文件或基线代码路径。

---

## 4. 阿里云 IAM 参考架构映射

### 4.1 映射总表

| 阿里云 IAM 构件 | Grape 对应设计 | 承载表 | 设计要点 |
|-----------------|----------------|--------|----------|
| 管理账号 / 成员账号 | 单管理面 + 多成员业务账号，按 `env` 隔离 | `iam_account`（`account_type`、`parent_account_id`、`env`） | 管理账号 `parent_account_id=0`；唯一管理账号通过应用约束 + 生成列唯一键补强（见 §7.5） |
| 资源目录 OU | 组织单元树，支持策略边界与授权继承 | `iam_ou`（`parent_id`、`path`、`level`、`scp_policy_ids`） | 物化路径 + 层级深度支撑祖先链；OU 是分域、继承与 SCP 挂载主轴 |
| RAM 用户 | 自然人主体（IAM 投影） | `iam_user`（`user_code`、`ou_id`、`idp_id`、`mfa_enabled`） | 与 `grape_accounts` 建映射，不重复建自然人主数据 |
| 用户组 | 人类角色组 / 部门组 / 自定义组 | `iam_group`、`iam_group_member` | 人类 RBAC 通过组承载；组成员支持 user 与 role 两种主体 |
| RAM 角色（含服务角色） | 服务 / Agent / 插件角色 | `iam_role`（`role_type`、`session_max_duration`、`baseline_policy_ids`） | 机器身份与人类身份分离；Agent/插件授权统一到角色模型 |
| 信任策略 | 角色可信主体与条件 | `iam_role_trust_policy`（`principal_type`、`principal_arn`、`condition_json`） | 运行时唯一信任真源；`iam_role.trust_policy_id` 为当前生效指针（见 §7.3） |
| 五类策略 | scp / identity / resource / trust / session | `iam_policy`、`iam_policy_version`、`iam_policy_binding`、`iam_binding_scope` | 版本化发布；SCP 是边界，session 是缩权快照，trust 是角色扮演门槛 |
| AssumeRole / STS | 角色扮演与会话签发 | `iam_role` + `iam_credential`（`cred_type=sts`）+ `iam_session` | 凭证是密钥生命周期，会话是访问上下文；二者分离 |
| 会话缩权（Session Policy） | 签发时快照，判定取交集 | `iam_session_policy`（`policy_doc`、`granted_actions`、`granted_resources`） | 只能收窄不能放大；快照与基线角色解耦，运行期不漂移 |
| 多租户 / 资源目录隔离 | tenant + OU 双层隔离 | `iam_tenant` + 全表 `tenant_id` | 逻辑隔离默认；物理隔离作为部署档位；`tenant_id=0` 语义见 §6.4 |
| 权限审批 | 申请—审批—授予闭环 | `iam_permission_request` + `iam_approval_record` | 发布人/审批人分离；与 `iam_policy_binding.source=approval` 对齐 |
| 审计（ActionTrail） | 逐判定与逐操作留痕 | `iam_audit_log` | 统一查询面；哈希链继续由现有 `audit_logs` 承担（见 §8.2 第 18 项） |
| 权限巡检 / 告警 / 复核 | 治理面三件套 | `iam_permission_check`、`iam_security_alert`、`iam_access_review` | 巡检出清单、告警出信号、复核出签字结论 |
| 云资源台账 | 资源 ARN 与归属 | `iam_cloud_resource` | resource 策略的判定目标索引 |
| 仓库 / 项目与分组授权 | 代码托管域授权 | `iam_repository`、`iam_repo_group`、`iam_repo_group_rel`、`iam_repo_member`、`iam_repo_group_member` | 支持 direct / group_inherited / org_inherited 三种来源与有效期 |
| 身份生命周期 | 入职/转岗/离职/停用/恢复 | `iam_identity_lifecycle_event` | 与现有 `identity_lifecycle.py` 对接；事件驱动撤销 |
| 有效权限快照 | 判定加速与解释面 | `iam_permission_snapshot` | 快照过期即 fail-closed；供 explain 回溯来源绑定 |

### 4.2 管理账号与成员账号

- **管理账号**：平台级控制面，负责策略发布、SCP 挂载、租户管理和跨账号授权审计。`account_type='management'`、`parent_account_id=0`。每个租户最多一个有效管理账号（§7.5）。
- **成员账号**：业务/环境账号，`account_type='member'`、`parent_account_id` 指向管理账号，`env` 区分 dev/test/staging/prod。
- **账号与 Grape 部署的关系**：当前单部署映射为一个管理账号；未来按环境/业务线拆成员账号。`root_uid` 对应云侧主账号 UID，`account_id` 对应云侧账号 ID。
- **账号不承载自然人身份**：自然人身份在 `iam_user` 投影中，账号是资源归属与边界单位；这与阿里云「账号是资源容器」的定位一致。

### 4.3 资源目录 OU

- **OU 树**：`iam_ou.parent_id` 自引用，`path` 物化路径，`level` 层级深度。`account_id` 绑定云账号，`scp_policy_ids` 挂载边界策略。
- **继承**：OU 是 SCP 与组织级授权的继承轴；判定时按 `path`/`level` 还原祖先链，避免递归查询。
- **与现有 organization 的映射**：现有 `organization`（含 `org_member`、`org_repo_*`）映射为 `iam_ou` 的一个组织节点；`iam_repository.org_id` 与 `iam_repo_group.org_id` 指向该 OU 的 `id`。个人组织同样落 OU，挂在平台默认租户/管理账号下。
- **与仓库分组的关系**：`iam_repo_group` 是代码仓库的项目分组，可由 OU 组织映射而来，也可独立建立；分组继承通过 `iam_repo_group_rel.inherit_from_parent` 控制。

### 4.4 五类策略与信任策略

| 策略类型 | 作用域 | 判定语义 | 挂载方式 | 与现状的关系 |
|----------|--------|----------|----------|--------------|
| SCP | 账号/OU 边界 | 有 SCP 挂载时，必须显式 Allow 且无 Deny；无挂载时不构成边界（兼容） | `iam_ou.scp_policy_ids`、`iam_policy.scope_account_id` / 绑定 `subject_type=account` | 基线无；P4 启用 |
| identity | 主体（user/group/role/account） | Allow 授权、Deny 否决；无 Allow 默认拒绝 | `iam_policy_binding` + `iam_binding_scope` | 设计单据输入；基线未合入 |
| resource | 资源（repo/云资源） | 资源侧 Allow/Deny；Deny 全局优先 | `iam_policy_binding.resource_scope` + 策略文档 principal | 基线无；P2/P4 |
| trust | 角色扮演 | 仅用于 AssumeRole 门槛，不参与普通 API 判定 | `iam_role_trust_policy` 为运行时真源；`iam_policy(policy_type='trust')` 为可复用模板 | 基线无；P2 |
| session | 单次会话 | 只能收窄基线权限，交集判定；签发时快照 | `iam_session_policy` 每会话一行；`iam_policy(policy_type='session')` 为模板 | 基线无；P3 |

**信任策略的边界**：信任策略只回答「谁可以扮演该角色、在什么条件下」，不回答「扮演后能做什么」；后者由角色基线策略 + 会话策略决定。这样避免把信任策略误用为授权策略。

**策略模板与运行时实例的区分**：
- `iam_policy`（含 `policy_type='trust'/'session'`）是可复用、可版本化的策略定义。
- `iam_role_trust_policy` 是某个角色当前的信任实例；`iam_session_policy` 是某次会话的缩权快照。
- 模板变更不自动改写运行时实例；实例由发布/签发动作显式生成，保证可追溯。

### 4.5 AssumeRole / STS 与会话缩权

角色扮演流程：

1. 调用方主体（user/role/service/agent/plugin）发起 AssumeRole，携带目标 `role_id`、目标账号、外部 ID、MFA、来源 IP、会话时长等上下文。
2. 判定链先做**信任校验**：按 `iam_role_trust_policy` 的 `principal_type` / `principal_arn` / `effect` / `condition_json` 匹配；无匹配 Allow 或存在 Deny → 拒绝。
3. 校验租户与账号边界、角色状态、会话时长上限（`session_max_duration`）。
4. 读取角色基线策略（`iam_role.baseline_policy_ids` 指向的策略版本集合），计算基线权限集。
5. 若请求携带会话策略（`session` 模板或直接策略文档），计算**交集**；交集结果写入 `iam_session_policy.policy_doc/granted_actions/granted_resources`，并记录 `baseline_role_id`。
6. 生成 `iam_credential`（`cred_type='sts'`、`access_key_id`、`expire_at`、状态）与 `iam_session`（`session_id`、`role_id`、`idp_session_id`、来源、状态、TTL）。
7. 明文/密钥材料只落 vault，`iam_credential` 仅存元数据与句柄；审计落 `iam_audit_log`。
8. 会话期间判定使用 session 快照；快照过期、凭证吊销、角色策略变更、生命周期事件均可触发会话关闭或 fail-closed。

**缩权规则**：`session_permissions ⊆ baseline_permissions`，任何不在交集内的 action/resource 一律不得放行；会话策略中的 Deny 只增强拒绝，不产生新的 Allow。

### 4.6 多租户

- **租户是隔离边界**：账单、数据隔离、策略边界、资源归属的最高层。当前单部署使用平台默认租户 `tenant_id=0`；SaaS/多客户场景为每个客户分配 `tenant_id>0`。
- **租户内结构**：`iam_tenant` → `iam_account`（管理/成员）→ `iam_ou`（组织/部门/项目）→ `iam_repository` / `iam_repo_group` / `iam_cloud_resource`。
- **隔离档位**：`iam_tenant.isolation_mode` 为 `logical`（共享库，按 `tenant_id` 行级隔离）或 `physical`（独立库/实例）。默认逻辑隔离，物理隔离作为 P4 部署档位。
- **判定强制**：所有判定上下文必须携带 `tenant_id`；缺失即 deny。跨租户访问只能通过 resource 策略显式授权 + 平台边界检查，不允许隐式继承。

### 4.7 采纳 / 裁剪 / 延后

| 阿里云能力 | 结论 | 说明 |
|-----------|------|------|
| 管理/成员账号、OU、五类策略、信任、AssumeRole/STS、会话缩权 | **采纳** | 与 31 张表一一对应，构成本文骨架 |
| SCP 完整生态（组织级策略包、合规包） | **裁剪后采纳** | 仅保留账号/OU 边界过滤；不引入阿里云策略包市场 |
| 资源目录跨云资源编排 | **延后** | 先覆盖 Grape 仓库/项目与云资源台账，跨云编排不在本期 |
| ActionTrail 全量事件 | **裁剪后采纳** | 保留统一审计查询面；哈希链继续用现有 `audit_logs`，不重复造链 |
| RAM 全量 OpenAPI | **不采纳** | Grape 只实现自身需要的判定/签发/治理接口 |
| 阿里云 ABAC 条件语法 | **裁剪后采纳** | 保留条件表达式与标签，采用受限白名单 AST，零 eval（与 #4424 的 C2 边界一致） |

---

## 5. 目标架构

### 5.1 分层与组件

| 层 | 组件 | 职责 | 主要表 | 对外接口 |
|----|------|------|--------|----------|
| 认证接缝 | IdP 适配器 | OIDC/SAML 登录、断言校验、属性映射、会话建立 | `iam_idp` | `/auth/*` 登录入口、回调 |
| 账号与租户 | 租户/账号/OU 服务 | 租户台账、管理/成员账号、OU 树、组织映射 | `iam_account`、`iam_tenant`、`iam_ou` | 管理面 API、内部契约 |
| 主体与角色 | 主体注册与角色服务 | 自然人投影、组、组成员、机器角色、信任策略、Agent 插件 | `iam_user`、`iam_group`、`iam_group_member`、`iam_role`、`iam_role_trust_policy`、`iam_agent_plugin` | 主体查询、角色扮演前置 |
| 授权判定（PDP） | 唯一 decide 入口 | 策略收集、边界过滤、信任校验、会话交集、deny-overrides、三态输出 | `iam_policy*`、`iam_policy_binding`、`iam_binding_scope`、`iam_permission_snapshot` | `decide()` / `can()` / `explain()` |
| 凭证与会话 | STS/凭证/会话服务 | 凭证签发、会话建立、缩权快照、吊销 | `iam_credential`、`iam_session`、`iam_session_policy` | 签发/吊销/查询 |
| 审批与治理 | 审批、审计、巡检、告警、复核 | 申请—审批—授予、审计、巡检、告警、访问复核 | `iam_permission_request`、`iam_approval_record`、`iam_audit_log`、`iam_permission_check`、`iam_security_alert`、`iam_access_review` | 治理面 API、证据包 |
| 资源与仓库授权 | 仓库/分组/云资源 | 仓库/项目台账、分组归属、成员授权、云资源台账 | `iam_repository`、`iam_repo_group`、`iam_repo_group_rel`、`iam_repo_member`、`iam_repo_group_member`、`iam_cloud_resource` | 仓库授权查询、同步任务 |
| 生命周期 | 生命周期服务 | 入职/转岗/离职/停用/恢复事件驱动撤销 | `iam_identity_lifecycle_event` | 事件接入、撤销编排 |
| PEP 适配 | 策略执行点 | 登录守卫、仓库角色、派发身份、路由守卫统一调用 decide | 无独立表 | 进程内适配 |

### 5.2 判定主链

```
① 构建上下文：tenant_id / account_id / OU path / session_id / env / ip / mfa / time / tags
② 解析主体：user / group / role / service / agent / plugin；校验主体状态
③ 信任校验（仅 AssumeRole）：principal + condition + 目标角色/账号/租户
④ SCP 边界：账号与 OU 祖先链的边界策略；有挂载则必须显式 Allow 且无 Deny
⑤ 资源解析：action 规范化 + resource ARN + 资源归属租户/账号
⑥ 策略收集：identity（user/group/role）+ resource（资源侧）
⑦ 合并判定：全局 Deny 一票否决；无 Allow 默认拒绝；readonly 在 Allow 之后降级
⑧ 会话缩权：与 session 快照取交集；快照过期/缺失（有会话要求时）→ deny
⑨ 兜底：租户缺失、主体停用、凭证过期、策略快照陈旧、依赖不可达 → deny
⑩ 输出三态 + 原因码；落审计与决策日志；按 revision 缓存
```

### 5.3 唯一 decide 入口契约 v2

**输入**：

| 字段 | 说明 |
|------|------|
| `subject` | 主体描述：`type`（user/group/role/service/agent/plugin）、`id`、`tenant_id`、`account_id`、`ou_path` |
| `action` | 规范化动作（如 `repo:read`、`repo:write`、`issue:create`、`plugin:invoke`） |
| `resource` | 资源 ARN 或资源描述：`type`、`id`、`tenant_id`、`account_id`、`org_id`、`repo_id`、`group_id` |
| `context` | `session_id`、`request_id`、`trace_id`、`ip`、`env`、`mfa`、`time`、`tags`、`policy_snapshot_revision` |
| `assume_role` | 可选：目标 `role_id`、`external_id`、目标账号、会话时长、会话策略 |

**输出**：

| 字段 | 说明 |
|------|------|
| `decision` | `allow` / `deny` / `readonly` |
| `reason_code` | 稳定错误码（如 `TENANT_MISSING`、`TRUST_DENIED`、`SCP_BOUNDARY_DENIED`、`POLICY_DENY`、`NO_ALLOW`、`SESSION_NARROWED`、`SNAPSHOT_STALE`、`DEPENDENCY_UNAVAILABLE`） |
| `policy_revision` / `data_revision` | 判定依据版本，支持回放与缓存失效 |
| `trace` | 可选的解释面链路（仅授权调用方或 `explain()` 返回） |
| `latency_ms` | 判定耗时，用于指标与审计 |

**硬约束**：

1. 所有判定必须经唯一入口；路由、服务、定时任务不得内联拼接策略。
2. 外部只暴露三态；内部 `indeterminate` 原因统一映射 `deny`，不向调用方暴露第四态。
3. 错误码稳定；新增原因只能追加，不得改变既有语义。
4. `explain()` 复用同一判定链的 trace，不得开第二判定链。
5. 所有拒绝必须落审计（至少包含 request_id、主体、动作、资源、原因码）。

### 5.4 关键场景

**场景 A：登录与身份建立**

1. OIDC/SAML 回调：校验 state/nonce、code、issuer、签名、受众、时效；映射 `claim_mapping` 到主体属性。
2. 解析/创建 `grape_accounts`（自然人主数据）与 `external_identities`（第三方身份行）；写 `iam_user` 投影（`user_code` 映射）。
3. 创建 `iam_session`（`idp_session_id` 关联 IdP 会话），签发访问令牌；令牌 claims 携带 `tenant_id`、`subject`、`session_id`、`token_version`。
4. 登录成功/失败、绑定/解绑、停用/恢复写审计；异常登录触发 `iam_security_alert`。

**场景 B：Agent 派发身份**

1. 任务派发解析 actor → `resolve_identity()`（现有 dispatch identity 开关 off/shadow/on 保留）。
2. ON 时映射到 `iam_role(role_type='agent')` 与 `iam_session`；会话策略由 Agent 插件授权（`iam_agent_plugin`）与任务上下文生成。
3. 取令牌仍走现有个人令牌链；IAM 只提供授权上下文与审计，不改变派发链的外部行为。
4. shadow/off 回滚开关保留；异常不阻断派发（现有语义），但判定失败按 fail-closed 处理授权动作。

**场景 C：仓库访问**

1. 路由/服务通过 PEP 调用 `decide(action='repo:read/write/admin', resource=repo ARN, context)`。
2. 资源解析：`iam_repository.repo_code` 映射 `repo_key`；`org_id` 指向 OU；成员授权来自 `iam_repo_member` / `iam_repo_group_member`。
3. 现有 VCS collaborator permission 只作为同步事实与 `repo_roles.py` 的兼容输入，不作为判定真源；同步失败时按 fail-closed 处理，不静默放行。
4. 跨组织/跨仓访问必须显式资源策略 + 对应 scope；否则 deny。

**场景 D：AssumeRole / STS**

见 §4.5。签发后 `iam_credential` 与 `iam_session` 同时存在；凭证吊销/会话关闭分别处理，任一失效即 fail-closed。

**场景 E：管理员操作**

1. 管理员主体仍走唯一 decide；管理员不是绕过判定的特权通道。
2. 策略发布、角色信任变更、SCP 挂载、租户配置等写操作进入审批流：申请人 ≠ 审批人；变更落 `iam_audit_log` 与现有审计链。
3. break-glass（#4424 FR-9）作为受控例外：TTL ≤ 4h、强制台账、告警、24h 复核；不得绕过审计与租户边界。

### 5.5 PEP 适配层

| 现状落点 | 目标角色 | 迁移方式 |
|----------|----------|----------|
| `auth_guards.py` | OAuth/生命周期 PEP 适配 | 保留流程控制；判定调用收敛到 decide；不再手写授权分支 |
| `repo_roles.py` | 仓库授权 PEP + VCS 事实同步 | 判定改调 decide；VCS collaborator 查询转为同步/校准任务 |
| `dispatch_identity/` | Agent 派发 PEP 适配 | 保留 off/shadow/on 开关；增加 IAM 角色/会话映射 |
| `routes/grape_auth.py` | 认证接缝 | 保持薄路由；业务规则留在 auth 领域与 IAM 服务 |
| 其它路由守卫 | PEP | 按迁移清单逐项替换，禁止新增内联判定 |

### 5.6 凭证与会话平面

- **凭证元数据**：`iam_credential` 只存 `credential_id`、主体/角色、类型（sts/ak）、`access_key_id`、状态、签发/过期/吊销时间、原因。
- **明文唯一处**：继续由 `vault.py`（`grape_t_plugin_credential_vault`）持有；`iam_credential` 通过句柄关联，不存明文、不存 secret。
- **会话**：`iam_session` 保存访问上下文；`iam_session_policy` 保存缩权快照。会话关闭/超时/吊销均更新状态并触发缓存失效。
- **与现有令牌**：`session_api_tokens` 仍是 API 令牌存储；新增 `session_id` 关联（通过令牌 claims 或解析映射），不改变既有令牌外部行为。
- **轮换与吊销**：凭证轮换只改 vault 与元数据状态；吊销即时生效（必要时提升 token_version），不等待缓存 TTL。

### 5.7 撤销、缓存与快照

- **写路径事件**：策略发布、绑定变更、组成员变更、角色信任变更、生命周期事件、凭证吊销、仓库成员同步均产生失效事件。
- **缓存键**：`tenant_id + subject_type + subject_id + policy_revision + data_revision`；命中前校验 revision 与过期时间。
- **快照**：`iam_permission_snapshot` 是加速与解释面，不是授权真源；状态 `active/stale/expired`，过期即 deny。
- **撤销时效**：热路径 ≤30s（与 #4415 FR-2.3 对齐），管理面近即时，凭证吊销即时。实现方式为事件失效 + 短 TTL 双保险。

### 5.8 部署形态

- **域归属**：IAM 仍在 mgmt 域（与 Issue #4283 的「权限域仍在 mgmt、其他域契约调用」一致），不新增第四数据域。
- **进程形态**：P0–P2 可与 mgmt 同进程；P3 起将 PDP 独立进程部署，使用独立只读 DB 账号（与 #4415 FR-5.1/5.2 对齐）；P4 支持 `isolation_mode=physical` 的租户独立部署。
- **契约调用**：其他域不得直连 IAM 表；通过 `decide()` / `explain()` / `snapshot()` 等契约调用，写操作走治理面 API。
- **降级**：提供 `deny_all` / `drain` 开关，1 请求内生效并留审计；默认 fail-closed。

---

## 6. 逻辑数据模型

### 6.1 分域总览（11 个分域）

| # | 分域 | 表 | 核心职责 |
|---|------|----|----------|
| 1 | 账号与租户 | `iam_account`、`iam_tenant` | 管理/成员账号、租户台账与隔离档位 |
| 2 | 目录与组织 | `iam_ou`、`iam_repository`、`iam_repo_group`、`iam_repo_group_rel` | OU 树、仓库/项目台账、仓库分组与归属 |
| 3 | 身份与联邦 | `iam_user`、`iam_group`、`iam_group_member`、`iam_idp` | 自然人投影、用户组、组成员、SAML/OIDC 身份源 |
| 4 | 角色与信任 | `iam_role`、`iam_role_trust_policy`、`iam_agent_plugin` | 服务/Agent/插件角色、信任策略、Agent 工具白名单 |
| 5 | 策略与绑定 | `iam_policy`、`iam_policy_version`、`iam_policy_binding`、`iam_binding_scope` | 五类策略定义、版本、主体绑定、绑定作用域 |
| 6 | 凭证与会话 | `iam_credential`、`iam_session`、`iam_session_policy` | 凭证生命周期、访问/Agent 会话、会话缩权快照 |
| 7 | 审批与治理 | `iam_permission_request`、`iam_approval_record`、`iam_audit_log`、`iam_permission_check`、`iam_security_alert`、`iam_access_review` | 申请—审批—授予、审计、巡检、告警、访问复核 |
| 8 | 资源台账 | `iam_cloud_resource` | 云资源 ARN、归属主体、标签 |
| 9 | 生命周期 | `iam_identity_lifecycle_event` | 入职/转岗/离职/停用/恢复事件 |
| 10 | 权限快照 | `iam_permission_snapshot` | 有效权限快照与来源回溯 |
| 11 | 仓库成员授权 | `iam_repo_member`、`iam_repo_group_member` | 仓库/分组级成员与角色档位 |

合计：2+4+4+3+4+3+6+1+1+1+2 = **31 张**，与用户 DDL 清单一致。逐表字段级清单见 `appendix-a-iam-ddl-catalog.md`。

### 6.2 31 表逐表职责与消费方

| # | 表 | 分域 | 职责 | 主要消费方 | 关键关系 |
|---|----|------|------|------------|----------|
| 1 | `iam_account` | 账号与租户 | 云侧账号容器（管理/成员、环境、根 UID、归属） | PDP 上下文、SCP、凭证/会话、审计 | `parent_account_id` 自引用；`tenant_id` |
| 2 | `iam_tenant` | 账号与租户 | 租户台账、隔离档位、策略边界、父租户、租户管理员 | 判定上下文、管理面、物理隔离编排 | `parent_tenant_id` 自引用；`admin_subject_id` |
| 3 | `iam_ou` | 目录与组织 | 组织单元树、物化路径、层级、SCP 挂载 | 作用域解析、SCP、组织授权、用户/角色归属 | `parent_id` 自引用；`account_id`；`scp_policy_ids` |
| 4 | `iam_repository` | 目录与组织 | 代码仓库/项目台账、可见性、默认角色、资源 ARN | 仓库授权、同步任务、resource 策略 | `org_id`、`parent_id`、`resource_arn` |
| 5 | `iam_repo_group` | 目录与组织 | 仓库分组/项目组树 | 仓库分组继承、组织映射 | `org_id`、`parent_id` |
| 6 | `iam_repo_group_rel` | 目录与组织 | 分组—仓库归属与父级继承开关 | 分组继承解析 | `group_id`、`repo_id`、`inherit_from_parent` |
| 7 | `iam_user` | 身份与联邦 | 自然人 IAM 投影（编码、登录名、邮箱、部门、OU、IdP、MFA） | 主体解析、组、策略绑定、审计、快照 | `ou_id`、`idp_id`；`user_code` 映射 grape-account |
| 8 | `iam_group` | 身份与联邦 | 人类角色组/部门组/自定义组 | 人类 RBAC、策略绑定、组成员 | `ou_id` |
| 9 | `iam_group_member` | 身份与联邦 | 组成员（user/role 多态主体）、有效期 | 组授权展开、主体解析 | `group_id`、`subject_type/subject_id` |
| 10 | `iam_idp` | 身份与联邦 | SAML/OIDC 身份源、issuer、SSO URL、断言映射 | 认证接缝、用户联邦、claim 映射 | `idp_code` 唯一 |
| 11 | `iam_role` | 角色与信任 | 服务/Agent/插件角色、账号/OU 归属、会话上限、基线策略 | AssumeRole、Agent 派发、凭证/会话 | `trust_policy_id`、`account_id`、`ou_id`、`baseline_policy_ids` |
| 12 | `iam_role_trust_policy` | 角色与信任 | 信任主体、ARN、效力、条件 | AssumeRole 信任校验 | `role_id`；`principal_type` |
| 13 | `iam_agent_plugin` | 角色与信任 | Agent 角色与插件授权、工具白名单、条件 | Agent 插件判定、派发身份 | `agent_role_id`、`plugin_id`；`allowed_tools` |
| 14 | `iam_policy` | 策略与绑定 | 五类策略定义、当前版本指针、默认效力、适用账号 | 策略发布、判定、解释面 | `current_version_id`、`scope_account_id` |
| 15 | `iam_policy_version` | 策略与绑定 | 策略版本、文档、状态、变更原因、发布信息 | 判定、版本回放、证据包 | `policy_id`；`(policy_id, version_no)` 唯一 |
| 16 | `iam_policy_binding` | 策略与绑定 | 主体—策略绑定、绑定类型、资源范围、条件、来源、有效期 | 判定、撤销、审批授予 | `subject_type/subject_id`、`policy_id` |
| 17 | `iam_binding_scope` | 策略与绑定 | 绑定的 org/repo/user 作用域、继承深度 | 层级作用域解析 | `binding_id`、`scope_level/scope_id`、`inherit_depth` |
| 18 | `iam_cloud_resource` | 资源台账 | 云资源 ARN、类型、账号、区域、归属主体、标签 | resource 策略、资产审计 | `resource_arn` 唯一；`account_id` |
| 19 | `iam_credential` | 凭证与会话 | 凭证元数据（sts/ak、AK ID、状态、有效期、吊销） | 凭证签发/吊销、审计、会话 | `subject_type/subject_id`、`role_id` |
| 20 | `iam_session` | 凭证与会话 | 访问/Agent 会话（主体、角色、IdP 会话、来源、状态、TTL） | 会话缩权、审计、撤销 | `subject_type/subject_id`、`role_id` |
| 21 | `iam_session_policy` | 凭证与会话 | 会话缩权快照（基线角色、策略文档、授予 action/resource） | 会话期判定 | `session_id`、`baseline_role_id` |
| 22 | `iam_permission_request` | 审批与治理 | 权限申请单（申请人、目标、理由、范围、时长、状态、幂等键） | 审批流、JIT/break-glass | `applicant_id`、`target_type/target_id` |
| 23 | `iam_approval_record` | 审批与治理 | 审批步骤记录（提交/批准/拒绝/评论/撤销、审批人） | 审批证据链、SoD | `request_id` |
| 24 | `iam_audit_log` | 审批与治理 | 统一审计查询面（trace、主体、动作、资源、结果、原始事件） | 合规、取证、解释面、巡检 | `trace_id`、`request_id`、多索引 |
| 25 | `iam_permission_check` | 审批与治理 | 权限巡检台账（月度/风险/孤儿、问题类型、风险级别、状态） | 安全巡检、治理看板 | `check_no` 唯一 |
| 26 | `iam_security_alert` | 审批与治理 | 高危告警（拒绝动作、AK 创建、策略变更、提权、异常登录） | 安全运营、通知通道 | `alert_no` 唯一；`triggered_at` |
| 27 | `iam_access_review` | 审批与治理 | 访问复核记录（周期、范围、复核人、状态、结论、到期） | 季度/年度复核、合规签字 | `review_no` 唯一；`tenant_id` |
| 28 | `iam_identity_lifecycle_event` | 生命周期 | 入职/转岗/离职/停用/恢复事件、前后角色、生效/处理状态 | 生命周期撤销、审计、同步 | `event_no` 唯一；`subject_type/subject_id` |
| 29 | `iam_permission_snapshot` | 权限快照 | 有效权限快照（动作/资源/来源绑定、基线角色、版本、有效期） | 判定加速、explain、回收分析 | `snapshot_id` 唯一；`tenant_id` |
| 30 | `iam_repo_member` | 仓库成员授权 | 仓库成员/组/角色多态主体、来源、继承、有效期、条件 | 仓库授权判定、同步 | `(repo_id, subject_type, subject_id)` 唯一 |
| 31 | `iam_repo_group_member` | 仓库成员授权 | 分组级成员授权、来源、继承、有效期、条件 | 分组继承判定、同步 | `(group_id, subject_type, subject_id)` 唯一 |

### 6.3 关系与基数

```
iam_tenant 1 ── N iam_account（tenant_id）
iam_account 1 ── N iam_ou（account_id）；iam_ou 自引用 parent_id
iam_ou 1 ── N iam_user / iam_group / iam_role（ou_id）
iam_account 1 ── N iam_role（account_id）
iam_idp 1 ── N iam_user（idp_id）
iam_user 1 ── N iam_group_member（subject_type='user'）
iam_group 1 ── N iam_group_member（group_id）
iam_role 1 ── N iam_group_member（subject_type='role'）
iam_role 1 ── N iam_role_trust_policy（role_id）；iam_role.trust_policy_id 为当前生效指针
iam_policy 1 ── N iam_policy_version（policy_id）；current_version_id 指向 active 版本
iam_policy 1 ── N iam_policy_binding（policy_id）
iam_policy_binding 1 ── N iam_binding_scope（binding_id）
iam_role 1 ── N iam_credential / iam_session（role_id）
iam_session 1 ── N iam_session_policy（session_id）
iam_permission_request 1 ── N iam_approval_record（request_id）
iam_repository 1 ── N iam_repo_member（repo_id）
iam_repo_group 1 ── N iam_repo_group_member（group_id）
iam_repo_group 1 ── N iam_repo_group_rel（group_id）── 1 iam_repository（repo_id）
iam_ou 1 ── N iam_repository / iam_repo_group（org_id）
```

说明：

- 31 张表均未声明物理外键（用户 DDL 无 `FOREIGN KEY`），因此关系由应用层与校验任务保证；本文不建议在首期强加物理外键，以免跨域/批量迁移锁与级联复杂度。
- `subject_type/subject_id` 为多态引用：`subject_id` 指向 `iam_user.id` / `iam_group.id` / `iam_role.id` / `iam_account.id` 中对应类型的数值主键。
- `iam_user.id` 是 IAM 域内数值主键；`user_code` 是外部稳定映射键（建议存 `grape_accounts.id` 的 UUID 字符串），对外契约仍以 `user_code`/登录名为准。

### 6.4 多租户与 OU 祖先链

**tenant_id 语义（含 §7.2 裁定）**：

| 场景 | `tenant_id` | 说明 |
|------|-------------|------|
| 平台默认租户 | `0` | 当前单部署、平台级共享对象；不是「无租户」 |
| 租户内业务对象 | `>0` | 必须是 `iam_tenant.id` 对应的租户 |
| `iam_tenant` 自身行 | 等于自身 `id` | 自引用，保持全表统一隔离列；父租户用 `parent_tenant_id` |
| 跨租户资源 | 资源 `tenant_id` 不变 | 通过 resource 策略显式授权，禁止隐式继承 |

**跨租户判定规则**：

1. 主体上下文必须携带 `tenant_id`；缺失即 deny。
2. 主体租户 ≠ 资源租户时，只有 resource 策略显式 Allow + 目标租户边界允许 + 平台管理员授权才可放行。
3. `tenant_id=0` 的平台对象默认不对租户主体开放；需要平台级策略显式授予。
4. 物理隔离档位下，跨租户访问直接拒绝，不进入策略求值。

**OU 祖先链**：

- 以 `iam_ou.path`（物化路径）+ `level` 还原祖先链，避免递归 SQL。
- 作用域继承按祖先链距离计算；`inherit_depth=0` 表示仅本节点（等值），`>0` 表示向下 N 层，`-1` 表示不限深度（仅平台根/受控授权使用）。
- 仓库分组继承额外受 `iam_repo_group_rel.inherit_from_parent` 控制；关闭时分组只作用于直接归属仓库。

### 6.5 策略文档结构（逻辑约定，非建表 DDL）

`iam_policy_version.policy_doc` / `iam_session_policy.policy_doc` / `iam_policy.policy_doc` 采用受限 JSON 结构：

```json
{
  "schema": "grape-iam-policy/v1",
  "statements": [
    {
      "sid": "AllowRepoRead",
      "effect": "allow",
      "principal": {"type": "user", "id": "..."},
      "action": ["repo:read"],
      "not_action": [],
      "resource": ["arn:grape:tenant/repo/org/repo/*"],
      "condition": {
        "env": {"equals": "prod"},
        "mfa": {"equals": true},
        "source_ip": {"in_cidr": ["10.0.0.0/8"]},
        "time": {"between": ["09:00", "18:00"]}
      }
    }
  ]
}
```

约束：

1. **零 eval**：条件只允许白名单操作符（`equals`、`not_equals`、`in`、`not_in`、`in_cidr`、`prefix`、`between`、`exists`），不得执行任意表达式。
2. **编译期校验**：action/resource 必须在动作目录与资源类型目录中登记；未登记即拒绝发布。
3. **版本化**：每次发布生成新 `iam_policy_version`；`draft/active/deprecated` 状态机；回滚即把历史版本重新置为 active。
4. **条件缺失语义**：上下文中缺少条件键时，按策略声明 `missing` 处理；默认 deny（PIP 属性面与 #4424 FR-7 对齐）。
5. **会话策略**：只允许 `effect=allow` 的收窄与显式 `deny`；不得包含 `principal` 扩大主体范围。
6. **策略级默认效力**：`iam_policy.effect_default` 仅用于策略文档未覆盖的匹配默认值；不得替代全局默认拒绝。identity/resource 默认 deny；SCP 挂载后默认 deny（必须显式 Allow）。

### 6.6 索引与热路径

- **判定热路径**：`iam_policy_binding(subject_type, subject_id)`、`iam_policy_binding(policy_id)`、`iam_binding_scope(binding_id, scope_level, scope_id)`、`iam_group_member(subject_type, subject_id)`、`iam_role_trust_policy(role_id)`、`iam_session(session_id)`、`iam_session_policy(session_id)`。
- **租户/快照**：`iam_permission_snapshot(tenant_id, subject_type, subject_id)`、`iam_permission_snapshot(expire_at)`；`iam_access_review(tenant_id, status)`。
- **凭证/审计**：`iam_credential(subject_type, subject_id)`、`iam_credential(expire_at)`；`iam_audit_log(event_time)`、`(subject_type, subject_id)`、`action`、`result`。
- **治理/告警**：`iam_permission_check(status, risk_level)`、`iam_security_alert(status, level)`、`iam_security_alert(triggered_at)`。
- **仓库/分组**：`iam_repository(org_id)`、`(parent_id)`；`iam_repo_member(subject_type, subject_id)`；`iam_repo_group_member(subject_type, subject_id)`；`iam_repo_group_rel(repo_id)`。
- **写路径防重**：全部 `uk_*` 唯一键；批量同步按唯一键幂等 upsert。

上述索引均为用户 DDL 已声明，不在本文新增；若后续落地发现热点缺口，应按「先度量、后加索引」原则另行提案。

### 6.7 冗余字段与一致性

| 冗余点 | 真源 | 一致性规则 |
|--------|------|------------|
| `iam_role.trust_policy_id` vs `iam_role_trust_policy.role_id` | `iam_role_trust_policy` | 同一事务写信任实例并更新指针；读路径以信任表按 `role_id` 为准；每日对账 |
| `iam_policy.current_version_id` + `iam_policy.policy_doc` vs `iam_policy_version.policy_doc` | `iam_policy_version` | 发布事务内：校验 → 新版本 draft → 旧 active 置 deprecated → 新版本 active → 更新 current 指针与冗余 `policy_doc`；校验哈希一致 |
| `iam_session_policy.baseline_role_id` vs `iam_role.baseline_policy_ids` | 签发时快照 | 会话签发时复制基线策略标识与文档摘要；运行期不重读角色基线；角色变更只影响新会话 |
| `iam_audit_log` vs 现有 `audit_logs` 哈希链 | 现有 `audit_logs` 链 | `iam_audit_log.raw_event` 携带链证明字段（seq/prev_hash/curr_hash）；双写与对账；后续统一需单独提案 |
| `iam_permission_snapshot` vs 实时策略 | 策略/绑定表 | 快照是加速视图；revision 不符或过期即重建；无法重建时 deny |
| `iam_repo_member.source/inherited_from_id` vs 分组/VCS | `iam_repo_member` / `iam_repo_group_member` | 同步任务计算来源；direct 与继承分离；VCS collaborator 仅作校准事实 |

### 6.8 通用约定

- **主键**：`id BIGINT UNSIGNED AUTO_INCREMENT`；业务唯一键用 `uk_*`。
- **租户**：全表 `tenant_id BIGINT UNSIGNED NOT NULL DEFAULT 0`；`iam_tenant` 自引用（§7.2）。
- **乐观锁**：`version INT NOT NULL DEFAULT 0`，更新 `WHERE version=?`。
- **逻辑删除**：`deleted TINYINT NOT NULL DEFAULT 0`；唯一键需与 `deleted` 协同设计（见 §7.5）。
- **审计列**：`created_at/updated_at/created_by/updated_by`；写入主体为 IAM 主体编码或操作者 ID。
- **命名**：唯一键 `uk_<table>_<cols>`，普通索引 `idx_<table>_<cols>`；与用户 DDL 保持一致。
- **时间**：DATETIME，UTC 存储/展示按平台约定；过期判断以服务端时间为准。

### 6.9 数据归属与跨域契约

- IAM 表归 mgmt 域所有；其他域只通过契约读取/判定，不直连表、不跨域写。
- 写操作只允许 IAM 管理面 API（策略发布、绑定、信任、租户、仓库同步、审批），并强制审计。
- 与 `docs/weekly-11/cross-domain-access-channel-analysis.md` 的口径一致：先修表归属，再谈通道；IAM 新增表不允许成为新的跨域直写源。

### 6.10 DDL 之外的落地约束（不改变 31 表基线）

以下约束由应用层、事务与对账保证；不在本文改表，但必须在实现单中落实：

1. **多租户唯一键命名空间**：DDL 中的 `uk_iam_account_account_code`、`uk_iam_user_login_name`、`uk_iam_group_group_code`、`uk_iam_role_role_code`、`uk_iam_policy_policy_code` 是全局唯一键。多租户下同名编码会冲突，落地时采用「租户前缀 + 业务编码」的全局编码规则；如需改为 `(tenant_id, code)`，须在实现单中提案并评审，不在本文擅自变更基线。
2. **每策略仅一个 active 版本**：DDL 无部分唯一索引，发布事务必须保证同一 `policy_id` 同时只有一个 `status='active'` 版本；对账任务扫描多 active 并告警。
3. **每租户仅一个有效管理账号**：见 §7.5；应用层事务 + 行锁/咨询锁，后续生成列唯一键提案。
4. **每会话仅一个有效缩权快照**：`iam_session_policy` 无 `session_id` 唯一键；签发与重签事务必须保证同一会话只有最新快照生效，旧快照标记失效/保留审计，不允许并行生效。
5. **幂等键唯一性**：`iam_permission_request.idempotency_key` 未声明唯一键；申请入口必须做幂等校验（应用层唯一约束或分布式锁），防止重复审批。
6. **审计 append-only**：`iam_audit_log`/`audit_logs` 只允许插入，不允许更新/删除；`deleted/version` 列不得用于改写历史；链校验任务定期运行。

---

## 7. DDL 6 项待裁定结论

> 本节对 Spec v2 §6 的 6 项待裁定项给出**明确结论**、落地方式与验收口径；结论在评审时可复核，但设计稿不回避。

### 7.1 `iam_permission_snapshot.tenant_id` / `iam_access_review.tenant_id` 的 NOT NULL 与 NULL 冲突

- **现象**：两表 `tenant_id BIGINT UNSIGNED NOT NULL DEFAULT 0 NULL`，`NOT NULL` 与尾部 `NULL` 冲突。
- **结论**：以 **`NOT NULL DEFAULT 0`** 生效；尾部 `NULL` 视为 DDL 笔误，不改变语义。物理建表时去掉尾部 `NULL`；迁移前用校验 SQL 确认无空值。
- **落地**：建表/迁移脚本在评审后由实现单执行；应用层写入必须显式带 `tenant_id`；禁止依赖数据库隐式默认掩盖缺失租户。
- **验收**：`information_schema.columns.IS_NULLABLE='NO'`；全表 `COUNT(*) WHERE tenant_id IS NULL = 0`；插入缺省租户的请求被拒绝并落审计。

### 7.2 `tenant_id=0` 语义与 `iam_tenant` 自身列

- **结论**：`tenant_id=0` 表示**平台默认租户/平台级共享对象**，不是「无租户」；`iam_tenant.id` 是租户主键，`iam_tenant.tenant_id` 固定为自身 `id`（自引用，保持全表统一列），父租户关系用 `parent_tenant_id`。
- **跨租户规则**：主体与资源租户必须一致；`0` 的平台对象默认不对租户主体开放；跨租户仅 resource 策略显式授权 + 平台边界 + 管理员授权；缺失 `tenant_id` 即 deny（见 §6.4）。
- **落地**：平台默认租户不强制落一行（用常量 0）；若需台账行，插入 `id=0` 的保留行时 `tenant_id=0`，禁止业务写入该行。租户写入服务统一设置 `tenant_id=id`。
- **验收**：跨租户用例全部 deny；平台对象对租户主体的默认访问 deny；`iam_tenant.tenant_id=id` 对账 100%。

### 7.3 `iam_role.trust_policy_id` 与 `iam_role_trust_policy.role_id` 双向引用

- **结论**：**`iam_role_trust_policy` 为信任策略运行时唯一真源**；`iam_role.trust_policy_id` 仅作为「当前生效信任实例/模板」指针，由信任策略服务在同一事务内维护。
- **写入口**：只允许信任策略服务写 `iam_role_trust_policy` 并同步更新 `iam_role.trust_policy_id`；其他模块不得单独改任一列。
- **读路径**：AssumeRole 信任校验按 `role_id` 读 `iam_role_trust_policy`；指针只用于展示/审计；对账任务检查指针存在且 `role_id` 匹配。
- **与 `iam_policy(policy_type='trust')` 的关系**：策略定义是可复用模板；实例表是运行时真源；模板变更不自动改写实例。
- **验收**：双写一致性对账 100%；孤立指针 0；无 `role_id` 的信任实例 0；并发发布用例不产生悬空指针。

### 7.4 `iam_policy.current_version_id + policy_doc` 与 `iam_policy_version.policy_doc` 冗余

- **结论**：**`iam_policy_version` 为策略文档真源**；`iam_policy.current_version_id` 指向 active 版本；`iam_policy.policy_doc` 是最新版本冗余快照，只用于列表/解释加速。
- **发布事务**：锁定策略行 → 校验新文档（动作/资源/条件/AST）→ 插入新版本 `draft` → 将该版本置 `active`、旧 active 置 `deprecated` → 更新 `current_version_id` 与 `policy_doc` → 提交；失败整体回滚。
- **一致性**：读判定只使用 `iam_policy_version`；`policy_doc` 与当前版本文档哈希必须一致；每日对账。
- **验收**：任意时刻 `current_version_id` 指向 `status='active'`；冗余文档哈希一致率 100%；回滚用例可恢复到历史 active 版本。

### 7.5 `iam_account` 唯一管理账号约束

- **结论**：每个租户最多一个有效管理账号（`account_type='management'` 且 `deleted=0`）。
- **落地**：由于 MySQL 不支持部分唯一索引，采用「应用层事务 + 行锁/咨询锁」写入约束，并补一个生成列唯一键提案：
  - `management_key` 生成列：管理账号且未删除时为 `tenant_id`，否则 `NULL`；对 `management_key` 建唯一索引（`NULL` 不参与唯一性）。
  - 该生成列属于后续实现单的 DDL 提案，不改变 31 张表的字段基线；在未落列前由应用层保证。
- **验收**：同一租户并发创建管理账号仅 1 成功；存量/增量扫描无重复；审计记录冲突拒绝。

### 7.6 `iam_session_policy.baseline_role_id` 与 `iam_role.baseline_policy_ids` 的缩权计算时点

- **结论**：**统一为会话签发时快照**。签发时读取 `iam_role.baseline_policy_ids` 对应的 active 策略版本，计算基线权限集，写入 `iam_session_policy.policy_doc/granted_actions/granted_resources`，并记录 `baseline_role_id` 与策略版本摘要。
- **运行期**：不重读 `iam_role.baseline_policy_ids`；角色策略变更只影响新会话；已有会话按快照执行，直到过期/吊销。若快照过期、revision 不符或无法解析 → deny（fail-closed）。
- **吊销联动**：角色/凭证/成员/生命周期事件可强制关闭会话（`iam_session.status='closed'`），不等待快照过期。
- **验收**：角色策略变更后旧会话权限不变；新会话使用新基线；快照过期用例 deny；强制关闭后下一请求 deny。

### 7.7 高扩展性论证

**1）分域扩展**
11 个分域各司其职：新增能力按域加表/加组件，不污染判定主链；治理面与凭证面独立演进，避免把审计/审批逻辑塞进 PDP。

**2）策略表达扩展**
- 策略文档 JSON + schema 版本；新增动作/资源类型只需登记目录，不改表结构。
- 条件使用受限白名单 AST，零 eval；新增操作符需代码评审与测试，避免策略语言失控。
- 策略版本化与回滚；解释面复用同一链，避免“第二套真相”。

**3）主体与作用域扩展**
- 主体多态：`subject_type + subject_id`；当前覆盖 user/group/role/account，Agent/插件通过 role 承载；新增主体类型通过枚举扩展 + 适配器接入。
- 作用域独立表 `iam_binding_scope`：新增 scope 维度（如环境、项目）不需要改绑定表；层级继承由 `inherit_depth` 与祖先链统一解释。
- OU 物化路径支持大规模组织树，避免递归查询；仓库分组独立继承开关，适配不同组织治理模式。

**4）租户与部署扩展**
- 全表 `tenant_id` + `iam_tenant.policy_boundary` + `isolation_mode`；逻辑隔离到物理隔离平滑升级。
- 分区/分库可按 `tenant_id` 或时间维度实施；PDP 独立进程与只读账号支持水平扩容。

**5）索引与性能扩展**
- 热路径索引覆盖 subject、policy、scope、session、expire；写路径唯一键幂等。
- 快照 + revision 缓存把重复判定降到 O(1) 读取；缓存失效由事件驱动，保证撤销时效。
- 审计表按月分区/归档，避免长表拖慢查询。

**6）治理扩展**
- 审批、巡检、告警、复核四类表独立；新增治理规则不改判定链。
- 权限使用分析可基于 `iam_permission_snapshot` + `iam_audit_log` 物化，90 天未使用回收只出清单不自动回收（与 #4424 FR-8 一致）。
- break-glass、SoD、PIP 作为治理/条件面增量，不引入第二判定入口。

**7）迁移扩展**
- 新增 `iam_*` 表与既有 grape-account 解耦；P1 只读投影，P2 双读，P3/P4 逐步切换；任一步可回滚。
- 数据模型不依赖物理外键，便于分批迁移与跨库部署；一致性由服务与对账保证。

---

## 8. 现状映射与迁移

### 8.1 基线事实

- `src/domains/mgmt/auth/` 29 个有效条目全部属于身份/登录/凭据/审计/仓库角色/派发身份面；**没有任何策略模型、角色信任、STS 会话缩权、多租户、审批与访问复核实现**。
- 31 张 `iam_*` 表中，约 6–8 张能与现状直接对接（`iam_user`/`iam_idp`/`iam_credential`/`iam_session` 概念、`iam_audit_log`、仓库授权表），其余为净新增能力。
- 现状核心表：`grape_accounts`、`external_identities`、`verification_codes`、`audit_logs`、`user_credentials`、`user_repos`、`organization`/`org_member`、`session_api_tokens`、`login_failures`，以及 vault/组织凭据格子等。

### 8.2 29 条现状映射摘要

> 逐条职责、关键符号、映射表、处置结论、差距与迁移动作见 `appendix-b-current-state-mapping.md`。

| # | 条目 | 现状职责 | 目标映射 | 处置 | 差距/迁移动作 |
|---|------|----------|----------|------|----------------|
| 1 | `grape_account_db.py` | `grape_accounts` + `external_identities` CRUD；账号与第三方绑定分离 | `iam_user`、`iam_idp` | 改造（主数据源保留） | `iam_user.user_code` 映射 `grape_accounts.id`；账号状态/密码仍以本模块为准 |
| 2 | `identity_lifecycle.py` | `external_identities` 身份行状态机（活跃/解绑/token 过期） | `iam_identity_lifecycle_event` | 改造 | 增加事件台账与撤销驱动；保留墓碑账本 |
| 3 | `identity_unbind.py` | 原子解绑：单语句条件 UPDATE | `iam_user`、`iam_idp` | 改造 | 解绑产出生命周期事件与审计 |
| 4 | `identity_email.py` | 第三方邮箱归一，OAuth 建号/登录判据 | `iam_user.email`、`iam_idp.claim_mapping` | 保留（应用规则） | 归一规则声明为 claim_mapping 消费方；不新增表 |
| 5 | `email_change.py` | 邮箱变更编排（值对象/端口/领域服务） | `iam_user.email`、`iam_identity_lifecycle_event` | 改造 | 变更挂审批或风险事件；审计对齐 |
| 6 | `email_service.py` | SMTP relay / Resend / DEV 三模式发信 | 无直接表；`iam_security_alert.notified_channels` | 保留（外部通道） | 仅作为告警/验证通知通道 |
| 7 | `verification.py` | 验证码门面：限流 + 发送/校验 + 错误码 | 无直接表（瞬态认证因子） | 保留 | 声明在 IAM 模型外；异常经 `iam_security_alert` 关联 |
| 8 | `verification_code.py` | 验证码值对象：生成/HMAC/UTC，纯计算 | 无直接表 | 保留 | 认证接缝内部实现 |
| 9 | `verification_store.py` | `verification_codes` 唯一 SQL 落点 | 无直接表 | 保留 | 标注「非 IAM 主数据」 |
| 10 | `password.py` | bcrypt(12) + SHA-256 预哈希 + 旧算法兼容 | `iam_user`（`password_expired_at`、`mfa_enabled`） | 保留（凭据因子） | 密码哈希仍在 grape-account；`iam_user` 不存哈希/版本 |
| 11 | `login_throttle.py` | 账号/IP 双维登录失败限流 | `iam_security_alert`（abnormal_login） | 改造 | 限流状态保留运行态；补异常登录告警出口 |
| 12 | `providers.py` | Provider 注册表 + 统一 OAuth 流程/缓存 | `iam_idp` | 改造 | `idp_code` 映射；避免双份身份源配置 |
| 13 | `credential_resolver.py` | 凭据读侧单点解析（原因码/来源日志） | `iam_credential` | 改造 | 解析器仍唯一读路径；按 `credential_id/status` 查询 |
| 14 | `credential_source.py` | 渠道凭据源抽象，唯一取 client_id/secret | `iam_credential` / vault | 保留 | OAuth client 凭据归 vault 边界，不塞进 `iam_credential` |
| 15 | `credential_cell.py` | user_id×org 维度管理端凭据格子 | `iam_credential`、`iam_binding_scope` | 改造 | `iam_credential` 无 org 维度；用作用域表达 org 隔离 |
| 16 | `credential_crypto.py` | AES-256-GCM 加解密与密钥轮换 | 无直接表（加密实现） | 保留 | `iam_credential` 无 key_id/轮换元数据；加密层留实现侧 |
| 17 | `vault.py` | 统一凭据库，全系统唯一持明文 | `iam_credential` | 保留（明文唯一处） | `iam_*` 不得存明文；元数据经句柄关联 vault |
| 18 | `audit.py` | append-only 审计 + 哈希链 | `iam_audit_log` | 改造（并入统一审计） | 保留现有链；`iam_audit_log` 投影/双写，raw_event 携带链证明 |
| 19 | `auth_guards.py` | OAuth 流程与生命周期守卫组件 | 判定层 PEP | 改造（PEP 适配） | 手写守卫收敛到唯一 decide；给出守卫→PEP 清单 |
| 20 | `repo_roles.py` | 实时查 VCS collaborator permission 判 admin | `iam_repository`、`iam_repo_member`、`iam_repo_group_member` | 改造 | VCS 由真源降为同步事实；定义 source/inherited_from_id |
| 21 | `dispatch_identity/` | 派发身份：值对象/枚举 + ORM 读账号 + TTL 缓存 + off/shadow/on | `iam_role(role_type='agent')`、`iam_agent_plugin`、`iam_session` | 改造 | Agent 派发映射到角色/会话；保留回滚开关 |
| 22 | `signup_policy.py` | 注册策略：邮箱/域名白名单优先于开放注册 | `iam_user` 创建策略、`iam_idp` | 保留（策略输入） | 白名单表暂不入 31 表；评审是否二期建模 |
| 23 | `retry_policy.py` | OAuth token 端点重试分类 | 无直接表 | 保留 | 韧性实现，不入 IAM 数据模型 |
| 24 | `business_data.py` | 占位账号「是否有业务数据」判定（三库四进程） | `iam_identity_lifecycle_event`（合并前置） | 保留（前置判定） | 与账号退役设计对齐，作为生命周期前置条件 |
| 25 | `account_existence.py` | 登录渠道账号存在性探测（found/not_found/unknown，fail-open） | 无直接表（瞬态认证） | 保留（认证接缝） | 探测结果与 IAM 主体状态无联动；标注在 IAM 模型外 |
| 26 | `beta_apply_email.py` | 内测申请邮箱本地留痕 + 建号/登录认领同步与所有权闸 | `iam_user`（邮箱属性）、`iam_identity_lifecycle_event` | 改造 | 邮箱认领/冲突接入生命周期事件与审计；邮箱真源仍为 grape-account |
| 27 | `client_ip.py` | 客户端 IP 解析（`TRUSTED_PROXY_IPS` 口径唯一实现） | 无直接表（认证接缝） | 保留（认证接缝） | 作为登录/限流/审计的 `source_ip` 统一口径 |
| 28 | `email_crypto.py` | 用户邮箱密文 + 盲索引编解码（AES-256-GCM 信封与密钥环） | `iam_user.email`（若采用密文/盲索引，实现契约） | 保留（加密实现） | 加密/盲索引留实现侧；`iam_user.email` 列形态由实现单裁定，不新增 IAM 表 |
| 29 | `beta_apply_verify.py` | 内测申请账号归属核验凭据（无状态签名 + 短 TTL + 进程级单次作废） | 无直接表（认证接缝） | 保留（认证接缝） | 核验结果可写生命周期事件/统一审计；核验凭据不持久化、不写 IAM 主数据表 |

### 8.3 grape-account 主数据与映射

**主数据边界**：

| 数据 | 真源 | IAM 处理 |
|------|------|----------|
| 自然人账号 ID / 用户名 / 邮箱 / 昵称 / 状态 / token_version | `grape_accounts` | `iam_user` 只读投影：`user_code` ← `grape_accounts.id`，`login_name` ← `username`，`email` ← `email`，`display_name` ← `nickname`，`last_login_at` ← `last_login_at` |
| 第三方身份行（provider/external_id/token/状态） | `external_identities` | `iam_idp` 映射 provider 配置；`iam_user.idp_id` 指向联邦来源；身份行状态仍由现有模块管理 |
| 密码哈希/算法版本 | `grape_accounts.password_hash` | 不进入 `iam_user`；`iam_user.password_expired_at` 仅作为策略属性 |
| 账号停用/注销/合并 | grape-account 状态机 + `business_data.py` | 产生 `iam_identity_lifecycle_event`，驱动 IAM 绑定/会话撤销 |
| 第三方凭据（OAuth/PAT/云凭据） | `user_credentials` + vault | `iam_credential` 元数据投影；明文只在 vault |
| API 令牌 | `session_api_tokens` | `iam_session` 关联安全会话；令牌外部行为不变 |
| 仓库成员事实 | `user_repos` / VCS collaborator | `iam_repo_member` 同步；`iam_repository` 台账 |

**映射规则**：

1. `iam_user.user_code` 必填且唯一（在 IAM 域内），建议直接存 `grape_accounts.id`（UUID 字符串，长度 36，符合 VARCHAR(64)）。
2. `iam_user.id` 为数值主键，只在 IAM 表内部引用；对外契约以 `user_code` 或登录名解析。
3. `iam_user` 不设账号状态字段；主体是否可用由 grape-account 状态 + 生命周期事件共同判定。
4. 不双写自然人主数据；P1 只做投影与只读校验，P2 起才允许 IAM 侧写入 IAM 专有属性（OU、IdP 映射、MFA 策略）。
5. `grape_accounts.id` 若存在非 UUID 的历史整型字符串，`user_code` 仍原样保存，不做二次编码。

### 8.4 迁移阶段与兼容

| 阶段 | 范围 | 写路径 | 读路径 | 回滚 |
|------|------|--------|--------|------|
| P0 盘点与映射 | 主体、组织、仓库、凭据、审计清单；建立 `user_code` 映射与对账 | 无 | 无 | 不涉及 |
| P1 账号与主体底座 | `iam_account`、`iam_tenant`、`iam_ou`、`iam_user`、`iam_group*`、`iam_idp` | IAM 专有属性可写；自然人主数据仍只读 | 双读（grape-account 权威） | 停写 IAM 专有属性 |
| P2 策略与判定 | `iam_policy*`、`iam_role`、`iam_role_trust_policy`、`iam_binding_scope`；decide v2 | 策略/绑定/信任可写 | 双读 + ENFORCE off 影子 | ENFORCE off；缓存失效 |
| P3 凭证会话与治理 | `iam_credential`、`iam_session`、`iam_session_policy`、`iam_audit_log`、巡检/告警/复核 | 签发/吊销/治理写 | 现有凭据/令牌链兼容 | 关闭签发、保留旧链 |
| P4 多租户与资源深化 | `iam_repository`/`iam_repo_group*`/`iam_repo_member`/`iam_repo_group_member`、`iam_cloud_resource`、SCP、物理隔离 | 仓库/资源/租户写 | 全量判定 + SCP | 回退 SCP/仓库同步；保留旧 VCS 事实 |

**迁移原则**：

1. **只增不减**：新增表与既有表并存；不删除 grape-account 主数据，不做破坏性改名。
2. **先读后写**：先投影/双读，验证一致后再切写路径。
3. **可回滚**：每阶段有开关与回滚脚本（实现单交付）；数据回滚不依赖删表。
4. **对账**：`user_code`、组、仓库成员、凭据元数据、审计链均有对账任务。
5. **审计不断链**：迁移期 `audit_logs` 链保持唯一真源；`iam_audit_log` 只投影，不拆链。

### 8.5 数据映射与回滚要点

- **主体**：`grape_accounts` → `iam_user`；`external_identities` → `iam_user.idp_id`/`iam_idp`；组与组织从 `org_member`/`organization` 映射到 `iam_group`/`iam_ou`，保留原始 ID 作为对账键。
- **仓库**：`user_repos.repo_key` → `iam_repository.repo_code`；`user_repos.role/is_admin` 作为 `iam_repo_member.role/source=direct` 的初始快照；VCS collaborator 作为校准。
- **凭据**：`user_credentials` 复合键 → `iam_credential.credential_id`；vault ref 保持稳定；OAuth client 凭据不进入 `iam_credential`。
- **审计**：`audit_logs` 全量投影到 `iam_audit_log`，`raw_event` 携带 `seq/prev_hash/curr_hash`；后续新事件双写。
- **回滚**：关闭 IAM 开关、恢复旧读路径、保留 IAM 表（不删数据）、清理未生效的绑定；审计记录保留。

---

## 9. 与既有判定语义的差异对照

> 既有语义来源：Issue #4415 FR-1（单一入口 / 三态 + deny 一票否决 / scope 严格等值 / fail-closed）与 Issue #4424 的复核结论。基线 `arch-weekly-11-yaw` 未合入对应实现，因此本节对「语义」而非「基线代码」做差异对照。

### 9.1 差异总表

| 语义项 | 既有结论 | 新设计 | 差异定性 | 理由 | 迁移影响 |
|--------|----------|--------|----------|------|----------|
| 唯一 decide 入口 | 所有判定经唯一入口，禁止路由内联 | 保留唯一入口；输入契约扩展为 v2（trust/SCP/session/tenant/context） | **扩展不改形** | 支撑 AssumeRole、SCP、会话缩权与多租户 | PEP 适配；旧调用点保留默认参数兼容 |
| deny-overrides | deny 一票否决（deny > readonly > allow） | 保留 deny 一票否决，并增加「SCP 边界未显式放行即边界拒绝」 | **强化** | 对齐 SCP 与最小权限 | SCP 为空时行为等价；P4 启用前双跑 |
| 三态 | 外部仅 allow/deny/readonly | 外部仍三态；内部新增 `indeterminate` 原因，统一映射 deny | **内部原因细分，外部语义不变** | 保持对外契约稳定，失败可诊断 | 错误码映射扩展；消费方无需改 |
| 严格等值 scope | `own_org/own_repo` 与角色行 scope_id 严格等值；平台级授予不豁免 | 升级为 org/repo/user 层级继承 + OU 祖先链 + 分组继承；平台级仅在显式边界 + SCP 下成立 | **BREAKING** | OU/分组能力必须生效 | 双读期 + level-0 等值保留 + ENFORCE on/off 对拍 |
| fail-closed | 超时/脏快照/未知 scope/无格 → deny | 保留并扩展：IdP/信任/会话/凭证过期/tenant 缺失/快照超期全部 deny | **范围扩展，方向不变** | 新信任/会话面不能放行兜底 | 新增拒绝原因与审计字段；补回放用例 |

### 9.2 唯一 decide 入口

- **结论**：沿用「唯一入口」的形式约束，扩展输入契约。
- **差异**：既有入口主要接收主体、动作、资源、scope；v2 增加租户、账号、OU 路径、会话、信任、MFA、环境、时间、快照 revision 与 AssumeRole 参数。
- **理由**：SCP、信任、会话缩权、多租户都需要上下文；如果继续在路由层拼装，必然出现第二判定链。
- **迁移影响**：
  - 入口函数保留兼容签名，新增上下文字段可选；缺省按兼容模式填充。
  - `auth_guards.py`、`repo_roles.py`、`dispatch_identity/` 改为 PEP 适配层，只负责收集上下文与映射错误。
  - 旧路由的内联判定按清单逐项替换；CI 增加「禁止新增内联判定」的扫描门禁。
- **验收**：所有授权点调用同一入口（覆盖率 100%）；旧 guard 零新增；`explain()` 与 `decide()` 结论一致。

### 9.3 deny-overrides

- **结论**：沿用 deny 一票否决；在判定链前增加 SCP 边界过滤，边界拒绝参与最终 deny。
- **差异**：从「策略集合内 deny 优先」扩展为「SCP 边界 + identity/resource 策略 + 会话策略」全链路 deny 优先。
- **理由**：多租户与 OU 边界需要更早收口；否则资源策略的 Allow 可能绕过组织边界。
- **迁移影响**：
  - SCP 未挂载时不过滤（行为等价）；挂载后必须显式 Allow 且无 Deny。
  - P4 启用前先补边界策略并 ENFORCE on/off 双跑；跨组织/跨仓 deny 用例必须仍为 deny。
- **验收**：allow+deny→deny；allow+readonly→readonly；SCP Deny/未 Allow→deny；跨租户→deny。

### 9.4 三态

- **结论**：对外维持 allow/deny/readonly 三态；内部新增 `indeterminate` 原因（信任/会话/IdP/快照/依赖失败），统一映射 `deny`。
- **差异**：不是新增第四态，而是把失败原因结构化，便于诊断与审计；错误码稳定。
- **理由**：对外契约稳定，避免调用方分支爆炸；同时满足 fail-closed 与可观测性。
- **迁移影响**：
  - 既有三态消费方无需改动；错误码映射表扩展。
  - 审计记录增加 reason_code；指标增加 indeterminate 分类。
- **验收**：外部响应永不出现 `indeterminate`；所有 indeterminate 均落 deny 与审计；错误码回归测试通过。

### 9.5 严格等值 scope → 层级继承（重点）

**结论**：这是重新设计中唯一的实质性破坏性变更。将「绑定作用域与角色行 scope_id 严格等值」升级为「org/repo/user 层级作用域 + OU 祖先链 + 仓库分组继承」。

**既有语义**：跨组织/跨仓用例必须 deny；`own_org/own_repo` 只比角色行 `scope_id`，平台级授予不豁免；未知 scope → deny。

**新语义**：

1. 绑定作用域记录在 `iam_binding_scope`：`scope_level ∈ {org, repo, user}`、`scope_id`、`inherit_depth`。
2. 目标资源解析出 `tenant_id/account_id/org_id/repo_id/user_id`；按作用域层级匹配：
   - `user`：仅目标主体自身；
   - `repo`：目标仓库本身；
   - `org`：目标组织及其后代（按 `inherit_depth`）；
   - 平台根（保留语义）：`scope_level='org'`、`scope_id=0`、`inherit_depth=-1`，仅平台管理员可写，必须显式边界 + SCP 放行。
3. **继承距离**：`inherit_depth=0` 表示等值（兼容既有语义）；`>0` 表示向下 N 层；`-1` 表示不限深度（仅平台根/受控授权）。
4. **OU 祖先链**：用 `iam_ou.path` 前缀与 `level` 判断祖先关系；目标组织不在绑定组织子树内 → 不匹配。
5. **仓库分组**：`iam_repo_group_rel.inherit_from_parent=1` 时才沿分组父链继承；否则仅直接归属。
6. **跨租户**：先做租户一致性检查；跨租户只能 resource 策略显式授权，层级继承不得跨越租户边界。
7. **默认拒绝**：无匹配绑定、未知 scope、未知 scope_level → deny。

**双读期设计**：

| 模式 | 读取 | 决策 | 用途 |
|------|------|------|------|
| `legacy` | 旧等值 scope + 旧表 | 旧引擎权威 | 默认；保证现状不变 |
| `dual` | 旧等值 + 新层级 | 旧引擎权威；新引擎影子计算 | 差异分析；新层级不得放行旧引擎**显式 deny** 的资源；旧引擎无绑定的资源仅允许通过新增层级绑定显式授予 |
| `hierarchical` | 新层级 | 新引擎权威；旧等值作为过渡期硬否决 | 切换后运行；逐步移除旧否决 |

**ENFORCE on/off 对拍**：

- `IAM_ENFORCE=off`：新引擎只记录影子决策，不影响线上；采集 `request_id`、主体、动作、资源、旧/新决策、原因码、耗时。
- `IAM_ENFORCE=on`：新引擎权威；对旧引擎**显式 deny** 的资源保持硬否决，直到对拍门禁通过；旧引擎无绑定的资源不构成否决，否则层级继承无法生效。
- **对拍门禁**：
  1. 跨租户/跨组织/跨仓的 allow 差异必须为 **0**；任何旧引擎**显式 deny** → 新 allow 都是阻断项。旧引擎「无绑定」→ 新 allow 仅允许出现在新增层级绑定的资源上，并逐条评审。
  2. 旧 allow → 新 deny 的差异必须逐条归因并签字；不得出现无原因拒绝。
  3. 新旧决策一致率按资源类型统计；核心仓库/云资源要求 100%，长尾资源 ≥99.9%。
  4. p99 延迟不超过既有 SLO；错误率不上升。
  5. 至少 7 天双跑与 30 天回放样本；样本覆盖登录、派发、仓库读写、AssumeRole、管理操作。
- **回滚**：切回 `legacy`/`ENFORCE=off`；清除缓存；保留新表数据；不删旧绑定。

**迁移影响**：

- 旧绑定继续按 level-0 等值生效；新绑定只对新资源/新主体启用层级。
- 跨组织/跨仓 deny 用例在两个引擎都必须 deny；新增 allow 仅限显式层级绑定。
- 数据迁移不重写旧 scope 语义；通过 `iam_binding_scope` 增量表达。
- 审计与解释面记录命中的 scope 与继承距离，便于复核。

**验收矩阵**：

| 用例 | 旧引擎 | 新引擎 | 期望 |
|------|--------|--------|------|
| 同组织等值授权 | allow | allow | 一致 |
| 子组织继承授权（新绑定） | 无记录（非显式 deny） | allow | 仅新绑定；记录差异并评审 |
| 跨组织访问 | deny | deny | 必须一致 |
| 跨仓访问 | deny | deny | 必须一致 |
| 平台根授权 | 无记录（非显式 deny） | allow（显式边界+SCP） | 仅平台管理员；强审计 |
| 未知 scope | deny | deny | 一致 |
| 租户缺失 | deny | deny | 一致 |
| 分组继承关闭 | deny | deny | 一致 |
| 分组继承开启 | deny | allow（有绑定） | 仅显式继承 |

### 9.6 fail-closed

- **结论**：保留并扩展 fail-closed 范围。
- **新增拒绝面**：IdP 不可达/断言无效、信任策略缺失或条件不满足、会话不存在/过期/已关闭、凭证过期/吊销、租户缺失或跨租户无授权、快照 revision 不符/过期、策略解析失败、依赖超时。
- **差异**：不是改变方向，而是把新引入的信任/会话/租户面纳入同一兜底。
- **迁移影响**：新增错误码与审计原因；补充回放用例；错误率指标区分「策略拒绝」与「依赖失败」，避免误判。
- **验收**：任何异常路径不得 500 或放行；全部落 deny + 审计；回放一致率 100%。

### 9.7 判定算法（伪代码）

```text
decide(req):
  ctx = build_context(req)
  if ctx.tenant_id is missing: return deny("TENANT_MISSING")
  subject = resolve_principal(ctx)
  if subject is missing or not active: return deny("SUBJECT_UNAVAILABLE")

  if req.assume_role:
      trust = eval_trust(req.role_id, subject, ctx)
      if trust != allow: return deny(trust.reason)   # TRUST_DENIED / CONDITION_FAILED
      if not same_tenant(subject, role) and not explicit_cross_tenant: return deny("TENANT_MISMATCH")

  resource = resolve_resource(req.resource, ctx)
  resource_p = collect_resource_policies(resource, ctx)
  if resource.tenant_id != ctx.tenant_id:
      if not resource_p.cross_tenant_explicit_allow or not tenant_boundary_allows(ctx):
          return deny("TENANT_MISMATCH")

  scp = eval_scp(account_chain(ctx), ou_ancestor_chain(ctx), req.action, resource)
  if scp.attached and not scp.explicit_allow: return deny("SCP_BOUNDARY_DENIED")
  if scp.deny: return deny("SCP_BOUNDARY_DENIED")

  identity = collect_identity_policies(subject, ctx)     # user/group/role
  combined = merge(identity, resource_p)
  if combined.has_deny: return deny("POLICY_DENY")
  if not combined.has_allow: return deny("NO_ALLOW")

  if req.session_id:
      session_policy = load_session_policy(req.session_id)
      if session_policy is missing or expired: return deny("SESSION_UNAVAILABLE")
      narrowed = intersect(combined, session_policy)
      if not narrowed.has_allow: return deny("SESSION_NARROWED")
      combined = narrowed

  if snapshot_required and snapshot_stale(ctx): return deny("SNAPSHOT_STALE")

  decision = "readonly" if combined.readonly else "allow"
  audit(req, decision, combined.trace)
  return decision
```

算法要求：任何步骤的异常都转为对应 deny 原因；不得抛出未捕获异常给调用方；trace 仅在授权调用方返回。

### 9.8 ENFORCE 切换与上线门禁

| 门禁 | 判据 | 未通过动作 |
|------|------|------------|
| G1 语义一致 | 5 项语义的对拍用例全部通过；跨租户/跨组织/跨仓 allow 差异 0 | 不切 ENFORCE on |
| G2 作用域 | level-0 等值用例与旧引擎一致；新层级用例仅新绑定生效 | 回退 dual |
| G3 失败关闭 | 异常/超时/快照过期全部 deny；错误码稳定 | 修复后重跑 |
| G4 性能 | 热路径 p99 ≤50ms、管理面 ≤200ms（与 #4415 NFR 对齐） | 优化缓存/索引 |
| G5 审计 | 拒绝 100% 落审计；链校验通过 | 补审计后重跑 |
| G6 回滚演练 | 开关回滚 1 分钟内恢复旧决策；无数据丢失 | 修复回滚脚本 |

---

## 10. 分阶段落地计划

> 每阶段可独立交付、独立回滚；阶段之间以只读投影/双读/开关衔接，不要求一次切换。

### P0 · 盘点与映射（设计确认后即可启动）

- **范围**：主体、组织、仓库、凭据、审计清单；`user_code` 映射；仓库/VCS 事实盘点；策略动作/资源目录初稿。
- **产出**：映射对账报告、动作/资源目录、迁移批次清单、回滚检查表。
- **退出标准**：`grape_accounts` ↔ `iam_user` 映射 100%；仓库与组织映射无冲突；审计链基线快照留存。
- **风险**：历史 ID 非 UUID、组织与 OU 语义不一致；以对账报告为准，不猜测。

### P1 · 账号与主体底座

- **表**：`iam_account`、`iam_tenant`、`iam_ou`、`iam_user`、`iam_group`、`iam_group_member`、`iam_idp`。
- **能力**：租户/账号/OU 台账；自然人投影；组与组成员；IdP 映射；身份生命周期事件接入。
- **写路径**：只写 IAM 专有属性；自然人主数据仍只读。
- **退出标准**：29 条现状中主体/组织/IdP 相关条目映射完成；投影一致率 100%；跨租户隔离用例通过。
- **回滚**：停写 IAM 专有属性；旧 grape-account 读路径不变。

### P2 · 策略与判定接入

- **表**：`iam_policy`、`iam_policy_version`、`iam_policy_binding`、`iam_binding_scope`、`iam_role`、`iam_role_trust_policy`、`iam_agent_plugin`。
- **能力**：策略发布/版本/回滚；主体绑定；作用域；角色信任；唯一 decide v2；PEP 收敛；ENFORCE off 影子。
- **退出标准**：判定入口覆盖率 100%；旧 guard 零新增；双读差异报告可解释；跨租户/跨组织/跨仓 deny 用例通过。
- **回滚**：ENFORCE off；恢复旧判定；新表保留。

### P3 · 凭证、会话与治理

- **表**：`iam_credential`、`iam_session`、`iam_session_policy`、`iam_audit_log`、`iam_permission_check`、`iam_security_alert`、`iam_access_review`。
- **能力**：STS/凭证签发与吊销；会话缩权；审计投影/双写；巡检、告警、季度复核；PDP 独立进程与只读账号。
- **退出标准**：凭证明文零副本；会话过期/吊销 fail-closed；审计链校验通过；复核证据包可导出。
- **回滚**：关闭签发；保留旧凭据/令牌链；审计双写保留。

### P4 · 多租户与仓库/资源授权深化

- **表**：`iam_repository`、`iam_repo_group`、`iam_repo_group_rel`、`iam_repo_member`、`iam_repo_group_member`、`iam_cloud_resource`；SCP 生效；`isolation_mode=physical`。
- **能力**：仓库/项目台账；分组继承；VCS 同步校准；云资源 ARN；SCP 边界；租户物理隔离。
- **退出标准**：仓库授权判定与 VCS 事实校准一致；SCP 双跑通过；物理隔离压测通过。
- **回滚**：回退 SCP/仓库同步；保留旧 VCS 事实；租户回逻辑隔离。

### 横切 · 审批、快照、生命周期

- **表**：`iam_permission_request`、`iam_approval_record`、`iam_permission_snapshot`、`iam_identity_lifecycle_event`。
- **接入**：P2 起接入快照与生命周期；P3 接入审批与 JIT/break-glass；P4 接入使用分析/回收清单。
- **退出标准**：申请人≠审批人；快照 revision 可回放；生命周期事件驱动撤销有审计。

---

## 11. 安全、合规与性能

### 11.1 威胁模型与控制

| 威胁 | 控制 |
|------|------|
| 租户逃逸 | 全表 `tenant_id`；上下文强制租户；资源归属校验；跨租户仅显式资源策略；物理隔离档位 |
| 作用域越权 | deny-overrides；level-0 等值保留；双读期旧 deny 硬否决；跨组织/跨仓用例；ENFORCE 对拍 |
| 信任策略混淆代理 | 信任主体精确匹配；ExternalId/来源账号/来源 IP/MFA 条件；禁止 `*` 主体；目标角色/账号校验 |
| 凭证泄露 | vault 唯一明文；`iam_credential` 仅元数据；日志脱敏；最小权限读取；轮换与吊销 |
| 审计篡改 | 现有 `audit_logs` 哈希链为真源；`iam_audit_log` 投影链证明；定期链校验；append-only |
| 会话固定/重放 | 随机 `session_id`；绑定主体/租户/来源；短 TTL；token_version 失效；一次性 code |
| 快照陈旧 | revision 校验；`expire_at`；过期即 deny；事件驱动失效 |
| 策略自授权 | 发布人≠审批人；策略变更审批；PDP 只读账号；SoD 冲突校验 |
| 依赖故障 | fail-closed；错误码区分；降级开关 `deny_all/drain`；指标告警 |

### 11.2 合规与治理

- **最小权限**：默认拒绝 + 显式 Allow + SCP 边界 + 会话缩权。
- **职责分离（SoD）**：申请人/审批人分离；策略发布/审批分离；PDP 无策略写权限（与 #4415 CON-5 对齐）。
- **break-glass**：受控例外，TTL ≤ 4h、强制台账、告警、24h 复核（#4424 FR-9）。
- **访问复核**：季度/年度复核，签字留痕；复核结果驱动撤销。
- **使用分析**：90 天未使用清单只出清单不自动回收（#4424 FR-8），由人工确认。
- **可解释性**：`explain()` 输出命中的策略、绑定、作用域与拒绝原因；非管理员只能查询自身。

### 11.3 性能与容量

- **热路径**：p99 ≤50ms（#4415 NFR）；管理面 ≤200ms。
- **缓存**：subject + revision 维度；命中率目标 ≥95%；失效事件驱动。
- **快照**：批量构建 / 增量失效；按租户/主体分片。
- **审计**：按月分区/归档；查询走 `event_time` 与主体索引；原始事件 JSON 压缩/冷存。
- **容量**：按租户与主体数线性扩展；策略数量增长通过版本化与编译缓存控制。

---

## 12. 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| 31 张表与 DDL 失真 | 高 | 附录 A 逐表字段级对照；6 项待裁定结论；评审逐表核对 |
| 层级 scope 引入越权 | 高 | 双读期 + level-0 等值保留 + 旧 deny 硬否决 + 跨组织/跨仓用例 + ENFORCE 对拍 |
| grape-account 双写导致主数据分裂 | 高 | 唯一自然人主数据源；P1 只读投影；不双写状态/密码 |
| VCS 角色与 IAM 授权漂移 | 中 | 同步任务 + 对账 + fail-closed；`source/inherited_from_id` 可追溯 |
| 审计链断裂 | 高 | 现有 `audit_logs` 链为真源；`iam_audit_log` 只投影；链校验告警 |
| 多租户隔离不彻底 | 高 | 全表 tenant + 上下文强校验 + 资源归属 + 跨租户用例 + 物理隔离 |
| 判定性能不达标 | 中 | 快照/缓存/revision；索引；PDP 水平扩容；压测门禁 |
| 迁移期行为回退 | 中 | 分阶段 + 开关 + 回滚演练 + 对账 |
| 策略表达力失控 | 中 | 受限白名单 AST、零 eval、编译期校验、版本化 |
| 审批流成为瓶颈 | 低 | JIT/break-glass 受控例外；批量审批；SLA 告警 |
| 既有设计口径漂移 | 中 | 差异对照表 + 迁移影响 + 双跑对拍；不以单据结论替代论证 |

---

## 13. 评审待确认项（不阻塞本文交付）

以下为设计落地的工程决策，本文给出推荐结论，评审时可最终确认：

1. **PDP 部署形态**：推荐 P3 起独立进程 + 只读 DB 账号；P0–P2 同进程。理由：降低改造跨度，同时满足数据面隔离目标。
2. **organization → OU 映射**：推荐 `organization` 映射为 `iam_ou`，`iam_repository.org_id`/`iam_repo_group.org_id` 指向该 OU；个人组织同样落 OU。理由：与 `iam_user.ou_id`、仓库 `org_id` 一致，避免新增组织表。
3. **仓库同步归属**：推荐 IAM 同步任务为仓库成员写入方，`repo_roles.py` 只读/校准；VCS collaborator 作为外部事实。理由：避免双写与判定时外部依赖。
4. **注册白名单**：推荐继续留在配置/运行态，不纳入 31 表二期；如需建模另开单。理由：当前 31 表无对应表，强行塞入会破坏基线。
5. **平台根作用域哨兵**：推荐 `scope_level='org'`、`scope_id=0`、`inherit_depth=-1` 表示平台根，仅平台管理员可写且必须 SCP 放行。理由：不改变 `iam_binding_scope` 枚举基线，统一层级算法。

以上均为非阻塞项；6 项 DDL 待裁定项已在 §7 给出结论，不留在开放问题中。

---

## 14. 验收自检

| Spec v2 验收项 | 本文证据 | 状态 |
|----------------|----------|------|
| 以阿里云 IAM 参考架构为基调：管理/成员账号、OU、五类策略、信任、AssumeRole/STS、多租户 | §4.1–§4.6 映射总表与分项；§5 判定主链 | 满足 |
| 31 张 `iam_*` DDL 逐表无失真并分域（11 域） | §6.1 分域（31/31）；§6.2 逐表职责；附录 A 字段级清单 | 满足 |
| grape-account 为现状基线与迁移输入 | §8.3 主数据边界与映射规则；§8.4 迁移阶段 | 满足 |
| 基线 `src/domains/mgmt/auth/` 全部 29 个有效条目逐条映射与差距（覆盖 Spec v2 所列 24 条） | §8.2 摘要；附录 B 29 条逐条 | 满足 |
| 与既有判定语义逐条差异/理由/迁移影响；严格等值 scope 升级需双读 + ENFORCE 对拍 | §9.1–§9.8（5/5 项 + 双读/对拍门禁） | 满足 |
| 事实源只用 Issue #4415/#4424/#4283 + `docs/weekly-11/` 实际文件 + 可核验代码路径；不引用 404 路径/未合入锚点 | §2.1 可定位来源；§2.2 排除项 | 满足 |
| 给出 DDL 6 项待裁定结论与高扩展性论证 | §7.1–§7.6 结论；§7.7 高扩展性 | 满足 |
| 交付边界：仅设计文档，不落 DDL、不改运行代码 | 本目录仅 Markdown 文档；无 SQL/代码变更 | 满足 |
| 目标分支标注 `arch-weekly-11-yaw`，落位 `docs/issue-4441/` | 文档头与 README | 满足 |

**计数自检**：

- 31 张 `iam_*` 表：附录 A 逐表 31 个二级标题；§6.1 分域合计 31。
- 11 个分域：§6.1 表 1–11。
- 29 个现状条目：附录 B 逐条 29 个二级标题；§8.2 表 1–29。
- 5 项判定语义：§9.2–§9.6 逐项。
- 6 项 DDL 待裁定：§7.1–§7.6 逐项。

---

## 15. 附录索引

- [附录 A：31 张 `iam_*` 表逐表字段级对照清单](./appendix-a-iam-ddl-catalog.md)
- [附录 B：29 条现状映射与差距清单](./appendix-b-current-state-mapping.md)
- [交付说明与文档索引](./README.md)

---

> 本文为 Issue #4441 的设计交付；实现落表、迁移脚本与代码改动不在本文范围，需评审通过后另开实现单。