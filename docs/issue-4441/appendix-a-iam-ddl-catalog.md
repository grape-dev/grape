# 附录 A：31 张 `iam_*` 表逐表字段级对照清单

> 归属文档：`grape-iam-architecture-design.md`（Issue #4441）  
> 目标分支：`arch-weekly-11-yaw`  
> 本附录只列逻辑字段清单，不包含建表语句；表名、字段、类型/约束、注释、主键、唯一键、索引均逐字取自用户提供的 31 张 DDL。

## A.0 总览

| 分域 | 表数 | 表 |
|------|------|----|
| 账号与租户 | 2 | `iam_account`, `iam_tenant` |
| 目录与组织 | 4 | `iam_ou`, `iam_repository`, `iam_repo_group`, `iam_repo_group_rel` |
| 身份与联邦 | 4 | `iam_user`, `iam_group`, `iam_group_member`, `iam_idp` |
| 角色与信任 | 3 | `iam_role`, `iam_role_trust_policy`, `iam_agent_plugin` |
| 策略与绑定 | 4 | `iam_policy`, `iam_policy_version`, `iam_policy_binding`, `iam_binding_scope` |
| 凭证与会话 | 3 | `iam_credential`, `iam_session`, `iam_session_policy` |
| 审批与治理 | 6 | `iam_permission_request`, `iam_approval_record`, `iam_audit_log`, `iam_permission_check`, `iam_security_alert`, `iam_access_review` |
| 资源台账 | 1 | `iam_cloud_resource` |
| 生命周期 | 1 | `iam_identity_lifecycle_event` |
| 权限快照 | 1 | `iam_permission_snapshot` |
| 仓库成员授权 | 2 | `iam_repo_member`, `iam_repo_group_member` |

合计 **31 张表 / 11 个分域**。字段总数：**504**；二级索引共 **67 个**（唯一键 28 + 普通索引 39，不含 31 个主键）。全部表取自 DDL 的 `ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`。

## A.1 逐表清单

### 分域：账号与租户

#### A.1.1 `iam_account`

- **表注释**：云账号（管理账号 / 成员业务账号）
- **分域**：账号与租户
- **职责**：云账号容器：管理/成员账号、环境、根 UID、父账号归属、租户。
- **主要消费方**：PDP 上下文、SCP、凭证/会话、审计
- **关键关系**：parent_account_id 自引用；tenant_id；account_id 映射云侧账号
- **扩展点**：新增 env/账号类型由 ENUM 扩展需评审；备注/标签可后续入 JSON

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `account_code` | `VARCHAR(64) NULL` | 账号编码 |
| `account_id` | `VARCHAR(64) NULL` | 云侧账号 ID |
| `account_name` | `VARCHAR(128) NULL` | 账号名称 |
| `account_type` | `ENUM('management','member') NULL` | 管理面 / 用户面 |
| `env` | `ENUM('dev','test','staging','prod','none') NULL` | 环境 |
| `root_uid` | `VARCHAR(128) NULL` | 主账号 UID |
| `parent_account_id` | `BIGINT UNSIGNED NULL` | 归属管理账号，0 为管理账号 |
| `remark` | `VARCHAR(512) NULL` | 备注 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_account_account_code` (`account_code`)
    KEY `idx_iam_account_account_type_env` (`account_type`, `env`)

**字段数**：16（与 DDL 一致）

#### A.1.2 `iam_tenant`

- **表注释**：租户台账
- **分域**：账号与租户
- **职责**：租户台账：编码、类型、隔离档位、父租户、租户管理员、策略边界。
- **主要消费方**：判定上下文、管理面、物理隔离编排
- **关键关系**：parent_tenant_id 自引用；admin_subject_id 指向主体；tenant_id 自引用
- **扩展点**：isolation_mode 可扩展为更多隔离档位；policy_boundary 为 JSON

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `tenant_code` | `VARCHAR(64) NULL` | 租户编码 |
| `tenant_name` | `VARCHAR(128) NULL` | 租户名称 |
| `tenant_type` | `ENUM('enterprise','business_line','saas') NULL` | 子公司 / 业务线 / 外部客户 |
| `isolation_mode` | `ENUM('logical','physical') NULL` | 逻辑 / 物理隔离 |
| `parent_tenant_id` | `BIGINT UNSIGNED NULL` | 上级租户 |
| `admin_subject_id` | `BIGINT UNSIGNED NULL` | 租户管理员主体 ID |
| `policy_boundary` | `JSON NULL` | 租户策略边界 |
| `region` | `VARCHAR(32) NULL` | 属地 / 地域 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_tenant_tenant_code` (`tenant_code`)
    KEY `idx_iam_tenant_parent_tenant_id` (`parent_tenant_id`)

**字段数**：16（与 DDL 一致）

### 分域：目录与组织

#### A.1.3 `iam_ou`

- **表注释**：组织单元 OU
- **分域**：目录与组织
- **职责**：组织单元树：物化路径、层级、绑定账号、SCP 挂载。
- **主要消费方**：作用域解析、SCP、组织授权、用户/角色归属
- **关键关系**：parent_id 自引用；account_id；scp_policy_ids
- **扩展点**：path/level 支撑大组织树；新增策略挂载走 JSON

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `ou_code` | `VARCHAR(64) NULL` | OU 编码 |
| `ou_name` | `VARCHAR(128) NULL` | OU 名称 |
| `parent_id` | `BIGINT UNSIGNED NULL` | 父 OU，0 为根 |
| `path` | `VARCHAR(512) NULL` | 物化路径 |
| `level` | `INT NULL` | 层级深度 |
| `account_id` | `BIGINT UNSIGNED NULL` | 绑定云账号 |
| `scp_policy_ids` | `JSON NULL` | 挂载的 SCP 策略 ID 列表 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_ou_ou_code` (`ou_code`)
    KEY `idx_iam_ou_parent_id` (`parent_id`)

**字段数**：15（与 DDL 一致）

#### A.1.4 `iam_repository`

- **表注释**：代码仓库 / 项目台账
- **分域**：目录与组织
- **职责**：代码仓库/项目台账：可见性、默认角色、组织归属、资源 ARN。
- **主要消费方**：仓库授权、同步任务、resource 策略
- **关键关系**：org_id 指向组织 OU；parent_id 自引用；resource_arn
- **扩展点**：repo_type/visibility 可扩展；ARN 统一资源命名

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `repo_code` | `VARCHAR(64) NULL` | 仓库编码 |
| `repo_name` | `VARCHAR(128) NULL` | 仓库名称 |
| `repo_type` | `ENUM('git_repo','project') NULL` | 仓库 / 项目 |
| `org_id` | `BIGINT UNSIGNED NULL` | 所属组织 OU |
| `parent_id` | `BIGINT UNSIGNED NULL` | 父项目 / 父仓库 |
| `path` | `VARCHAR(512) NULL` | 物化路径 |
| `visibility` | `ENUM('private','internal','public') NULL` | 可见性 |
| `default_role` | `ENUM('owner','maintainer','developer','reporter','guest') NULL` | 默认角色 |
| `account_id` | `BIGINT UNSIGNED NULL` | 所属云账号 |
| `resource_arn` | `VARCHAR(255) NULL` | 对应云资源 ARN |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_repository_repo_code` (`repo_code`)
    KEY `idx_iam_repository_org_id` (`org_id`)
    KEY `idx_iam_repository_parent_id` (`parent_id`)

**字段数**：18（与 DDL 一致）

#### A.1.5 `iam_repo_group`

- **表注释**：仓库分组 / 项目组
- **分域**：目录与组织
- **职责**：仓库分组/项目组树。
- **主要消费方**：仓库分组继承、组织映射
- **关键关系**：org_id；parent_id 自引用；path
- **扩展点**：分组层级可扩展；与 organization 映射需评审确认

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `group_code` | `VARCHAR(64) NULL` | 分组编码 |
| `group_name` | `VARCHAR(128) NULL` | 分组名称 |
| `org_id` | `BIGINT UNSIGNED NULL` | 所属组织 OU |
| `parent_id` | `BIGINT UNSIGNED NULL` | 父分组 |
| `path` | `VARCHAR(512) NULL` | 物化路径 |
| `description` | `VARCHAR(512) NULL` | 描述 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_repo_group_group_code` (`group_code`)
    KEY `idx_iam_repo_group_org_id` (`org_id`)
    KEY `idx_iam_repo_group_parent_id` (`parent_id`)

**字段数**：14（与 DDL 一致）

#### A.1.6 `iam_repo_group_rel`

- **表注释**：分组-仓库归属
- **分域**：目录与组织
- **职责**：分组—仓库归属与父级继承开关。
- **主要消费方**：分组继承解析
- **关键关系**：group_id；repo_id；inherit_from_parent
- **扩展点**：inherit_from_parent 控制继承；可扩展排序/权重

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `group_id` | `BIGINT UNSIGNED NULL` | 仓库分组 ID |
| `repo_id` | `BIGINT UNSIGNED NULL` | 仓库 ID |
| `inherit_from_parent` | `TINYINT NULL` | 是否继承上级分组授权 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_repo_group_rel_group_id_repo_id` (`group_id`, `repo_id`)
    KEY `idx_iam_repo_group_rel_repo_id` (`repo_id`)

**字段数**：11（与 DDL 一致）

### 分域：身份与联邦

#### A.1.7 `iam_user`

- **表注释**：自然人用户（RAM 用户）
- **分域**：身份与联邦
- **职责**：自然人 IAM 投影：编码、登录名、邮箱、部门、OU、IdP、MFA、密码失效时间。
- **主要消费方**：主体解析、组、策略绑定、审计、快照
- **关键关系**：ou_id；idp_id；user_code 映射 grape-account；tenant_id
- **扩展点**：不存密码哈希/账号状态；部门/属性可扩展

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `user_code` | `VARCHAR(64) NULL` | 用户编码 |
| `login_name` | `VARCHAR(64) NULL` | 登录名 |
| `display_name` | `VARCHAR(128) NULL` | 显示名 |
| `email` | `VARCHAR(128) NULL` | 邮箱 |
| `mobile` | `VARCHAR(32) NULL` | 手机号 |
| `dept_code` | `VARCHAR(64) NULL` | 部门编码 |
| `ou_id` | `BIGINT UNSIGNED NULL` | 归属 OU |
| `idp_id` | `BIGINT UNSIGNED NULL` | 联邦来源 |
| `ram_uid` | `VARCHAR(128) NULL` | 云侧 RAM UID |
| `user_type` | `ENUM('employee','ops','admin') NULL` | 员工 / 运维 / 管理员 |
| `mfa_enabled` | `TINYINT NULL` | 是否强制 MFA |
| `password_expired_at` | `DATETIME NULL` | 密码失效时间 |
| `last_login_at` | `DATETIME NULL` | 最近登录时间 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_user_login_name` (`login_name`)
    KEY `idx_iam_user_ou_id` (`ou_id`)
    KEY `idx_iam_user_dept_code` (`dept_code`)

**字段数**：21（与 DDL 一致）

#### A.1.8 `iam_group`

- **表注释**：用户组
- **分域**：身份与联邦
- **职责**：人类角色组/部门组/自定义组。
- **主要消费方**：人类 RBAC、策略绑定、组成员
- **关键关系**：ou_id；group_code 唯一
- **扩展点**：group_type 可扩展；描述字段承载说明

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `group_code` | `VARCHAR(64) NULL` | 组编码 |
| `group_name` | `VARCHAR(128) NULL` | 组名称 |
| `group_type` | `ENUM('role_group','dept_group','custom') NULL` | 角色组 / 部门组 / 自定义 |
| `ou_id` | `BIGINT UNSIGNED NULL` | 归属 OU |
| `description` | `VARCHAR(512) NULL` | 描述 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_group_group_code` (`group_code`)

**字段数**：13（与 DDL 一致）

#### A.1.9 `iam_group_member`

- **表注释**：组成员关联
- **分域**：身份与联邦
- **职责**：组成员：user/role 多态主体、有效期。
- **主要消费方**：组授权展开、主体解析
- **关键关系**：group_id；subject_type/subject_id；valid_from/valid_to
- **扩展点**：多态主体可扩展；有效期支持临时授权

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `group_id` | `BIGINT UNSIGNED NULL` | 用户组 ID |
| `subject_type` | `ENUM('user','role') NULL` | 成员主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 成员主体 ID |
| `valid_from` | `DATETIME NULL` | 生效时间 |
| `valid_to` | `DATETIME NULL` | 失效时间 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_group_member_group_id_subject_type_subject_id` (`group_id`, `subject_type`, `subject_id`)
    KEY `idx_iam_group_member_subject_type_subject_id` (`subject_type`, `subject_id`)

**字段数**：13（与 DDL 一致）

#### A.1.10 `iam_idp`

- **表注释**：身份提供商（SAML / OIDC 联邦）
- **分域**：身份与联邦
- **职责**：SAML/OIDC 身份源：issuer、SSO URL、元数据、断言映射。
- **主要消费方**：认证接缝、用户联邦、claim 映射
- **关键关系**：idp_code 唯一；tenant_id
- **扩展点**：claim_mapping JSON；协议扩展需评审

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `idp_code` | `VARCHAR(64) NULL` | 身份源编码 |
| `idp_name` | `VARCHAR(128) NULL` | 身份源名称 |
| `protocol` | `ENUM('saml','oidc') NULL` | 协议 |
| `issuer` | `VARCHAR(255) NULL` | 颁发方标识 |
| `sso_url` | `VARCHAR(255) NULL` | 单点登录地址 |
| `metadata_text` | `TEXT NULL` | 元数据 / 证书 |
| `claim_mapping` | `JSON NULL` | 断言属性映射 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_idp_idp_code` (`idp_code`)

**字段数**：15（与 DDL 一致）

### 分域：角色与信任

#### A.1.11 `iam_role`

- **表注释**：角色（服务 / Agent / 插件）
- **分域**：角色与信任
- **职责**：服务/Agent/插件角色：账号/OU 归属、会话上限、基线策略。
- **主要消费方**：AssumeRole、Agent 派发、凭证/会话
- **关键关系**：trust_policy_id；account_id；ou_id；baseline_policy_ids
- **扩展点**：role_type 可扩展；基线策略为 JSON 快照

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `role_code` | `VARCHAR(64) NULL` | 角色编码 |
| `role_name` | `VARCHAR(128) NULL` | 角色名称 |
| `role_type` | `ENUM('service','agent','plugin') NULL` | 服务 / Agent / 插件 |
| `trust_policy_id` | `BIGINT UNSIGNED NULL` | 信任策略 ID |
| `ram_role_name` | `VARCHAR(128) NULL` | 云侧角色名 |
| `ram_role_arn` | `VARCHAR(255) NULL` | 云侧角色 ARN |
| `account_id` | `BIGINT UNSIGNED NULL` | 所属云账号 |
| `ou_id` | `BIGINT UNSIGNED NULL` | 归属 OU |
| `session_max_duration` | `INT NULL` | 凭证有效期上限（秒） |
| `baseline_policy_ids` | `JSON NULL` | 基线策略 ID 快照 |
| `description` | `VARCHAR(512) NULL` | 描述 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_role_role_code` (`role_code`)
    KEY `idx_iam_role_role_type_account_id` (`role_type`, `account_id`)

**字段数**：19（与 DDL 一致）

#### A.1.12 `iam_role_trust_policy`

- **表注释**：角色信任策略
- **分域**：角色与信任
- **职责**：角色信任策略：可信主体、ARN、效力、条件。
- **主要消费方**：AssumeRole 信任校验
- **关键关系**：role_id；principal_type；condition_json
- **扩展点**：条件 JSON；信任实例运行时真源

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `trust_code` | `VARCHAR(64) NULL` | 信任策略编码 |
| `role_id` | `BIGINT UNSIGNED NULL` | 关联角色 ID |
| `principal_type` | `ENUM('account','user','role','service','idp') NULL` | 可信主体类型 |
| `principal_arn` | `VARCHAR(255) NULL` | 可信主体 ARN |
| `effect` | `ENUM('allow','deny') NULL` | 效力 |
| `condition_json` | `JSON NULL` | 条件约束 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_role_trust_policy_trust_code` (`trust_code`)
    KEY `idx_iam_role_trust_policy_role_id` (`role_id`)

**字段数**：14（与 DDL 一致）

#### A.1.13 `iam_agent_plugin`

- **表注释**：Agent-插件授权
- **分域**：角色与信任
- **职责**：Agent-插件授权：工具白名单、条件。
- **主要消费方**：Agent 插件判定、派发身份
- **关键关系**：agent_role_id；plugin_id；allowed_tools
- **扩展点**：allowed_tools/condition JSON；插件标识为字符串

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `agent_role_id` | `BIGINT UNSIGNED NULL` | Agent 角色 ID |
| `plugin_id` | `VARCHAR(64) NULL` | 插件标识 |
| `plugin_name` | `VARCHAR(128) NULL` | 插件名称 |
| `allowed_tools` | `JSON NULL` | 允许工具 / Action |
| `condition_json` | `JSON NULL` | 附加条件 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_agent_plugin_agent_role_id_plugin_id` (`agent_role_id`, `plugin_id`)

**字段数**：13（与 DDL 一致）

### 分域：策略与绑定

#### A.1.14 `iam_policy`

- **表注释**：策略定义（五类策略）
- **分域**：策略与绑定
- **职责**：五类策略定义：当前版本指针、默认效力、适用账号。
- **主要消费方**：策略发布、判定、解释面
- **关键关系**：current_version_id；scope_account_id；policy_type
- **扩展点**：policy_type 五类固定；policy_doc 为冗余快照

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `policy_code` | `VARCHAR(64) NULL` | 策略编码 |
| `policy_name` | `VARCHAR(128) NULL` | 策略名称 |
| `policy_type` | `ENUM('scp','identity','resource','trust','session') NULL` | 策略类型 |
| `effect_default` | `ENUM('allow','deny') NULL` | 默认效力 |
| `current_version_id` | `BIGINT UNSIGNED NULL` | 当前版本 ID |
| `scope_account_id` | `BIGINT UNSIGNED NULL` | 适用账号 |
| `policy_doc` | `JSON NULL` | 最新 Statement 冗余 |
| `description` | `VARCHAR(512) NULL` | 描述 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_policy_policy_code` (`policy_code`)
    KEY `idx_iam_policy_policy_type` (`policy_type`)

**字段数**：16（与 DDL 一致）

#### A.1.15 `iam_policy_version`

- **表注释**：策略版本
- **分域**：策略与绑定
- **职责**：策略版本：文档、状态、变更原因、发布信息。
- **主要消费方**：判定、版本回放、证据包
- **关键关系**：policy_id；version_no 唯一；status
- **扩展点**：版本状态机；文档 JSON schema 版本化

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `policy_id` | `BIGINT UNSIGNED NULL` | 策略 ID |
| `version_no` | `INT NULL` | 版本号 |
| `policy_doc` | `JSON NULL` | Statement 明细 |
| `status` | `ENUM('draft','active','deprecated') NULL` | 版本状态 |
| `change_reason` | `VARCHAR(512) NULL` | 变更原因 |
| `published_by` | `VARCHAR(64) NULL` | 发布主体 |
| `published_at` | `DATETIME NULL` | 发布时间 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_policy_version_policy_id_version_no` (`policy_id`, `version_no`)

**字段数**：15（与 DDL 一致）

#### A.1.16 `iam_policy_binding`

- **表注释**：主体-策略绑定
- **分域**：策略与绑定
- **职责**：主体—策略绑定：多态主体、资源范围、条件、来源、有效期。
- **主要消费方**：判定、撤销、审批授予
- **关键关系**：subject_type/subject_id；policy_id；source
- **扩展点**：binding_type/source 可扩展；resource_scope/condition JSON

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `binding_code` | `VARCHAR(64) NULL` | 绑定编码 |
| `subject_type` | `ENUM('user','group','role','account') NULL` | 主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `policy_id` | `BIGINT UNSIGNED NULL` | 策略 ID |
| `binding_type` | `ENUM('direct','group_inherited') NULL` | 直接授予 / 组继承 |
| `resource_scope` | `JSON NULL` | 资源范围 |
| `condition_json` | `JSON NULL` | 绑定条件 |
| `valid_from` | `DATETIME NULL` | 生效时间 |
| `valid_to` | `DATETIME NULL` | 失效时间 |
| `source` | `ENUM('manual','approval','sync') NULL` | 来源 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_policy_binding_binding_code` (`binding_code`)
    KEY `idx_iam_policy_binding_subject_type_subject_id` (`subject_type`, `subject_id`)
    KEY `idx_iam_policy_binding_policy_id` (`policy_id`)

**字段数**：18（与 DDL 一致）

#### A.1.17 `iam_binding_scope`

- **表注释**：绑定作用域扩展
- **分域**：策略与绑定
- **职责**：绑定作用域：org/repo/user、继承深度。
- **主要消费方**：层级作用域解析
- **关键关系**：binding_id；scope_level/scope_id；inherit_depth
- **扩展点**：scope_level 枚举；inherit_depth 支持层级继承

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `binding_id` | `BIGINT UNSIGNED NULL` | 策略绑定 ID |
| `scope_level` | `ENUM('org','repo','user') NULL` | 作用域层级 |
| `scope_id` | `BIGINT UNSIGNED NULL` | 作用域对象 ID |
| `inherit_depth` | `INT NULL` | 继承层级深度 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_binding_scope_binding_id_scope_level_scope_id` (`binding_id`, `scope_level`, `scope_id`)

**字段数**：12（与 DDL 一致）

### 分域：凭证与会话

#### A.1.18 `iam_credential`

- **表注释**：凭证记录
- **分域**：凭证与会话
- **职责**：凭证元数据：sts/ak、AK ID、状态、有效期、吊销。
- **主要消费方**：凭证签发/吊销、审计、会话
- **关键关系**：subject_type/subject_id；role_id；expire_at
- **扩展点**：不存明文；cred_type 可扩展；吊销原因

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `credential_id` | `VARCHAR(128) NULL` | 凭证标识 |
| `subject_type` | `ENUM('user','role') NULL` | 主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `role_id` | `BIGINT UNSIGNED NULL` | 扮演来源角色 |
| `cred_type` | `ENUM('sts','ak') NULL` | 临时凭证 / 长期密钥 |
| `access_key_id` | `VARCHAR(128) NULL` | AK 标识 |
| `status` | `ENUM('active','expired','revoked') NULL` | 凭证状态 |
| `issued_at` | `DATETIME NULL` | 签发时间 |
| `expire_at` | `DATETIME NULL` | 失效时间 |
| `revoked_at` | `DATETIME NULL` | 回收时间 |
| `revoke_reason` | `VARCHAR(255) NULL` | 回收原因 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_credential_credential_id` (`credential_id`)
    KEY `idx_iam_credential_subject_type_subject_id` (`subject_type`, `subject_id`)
    KEY `idx_iam_credential_expire_at` (`expire_at`)

**字段数**：19（与 DDL 一致）

#### A.1.19 `iam_session`

- **表注释**：访问 / Agent 会话
- **分域**：凭证与会话
- **职责**：访问/Agent 会话：主体、角色、IdP 会话、来源、状态、TTL。
- **主要消费方**：会话缩权、审计、撤销
- **关键关系**：subject_type/subject_id；role_id；session_id 唯一
- **扩展点**：会话状态机；来源字段审计

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `session_id` | `VARCHAR(128) NULL` | 会话标识 |
| `subject_type` | `ENUM('user','role') NULL` | 主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `role_id` | `BIGINT UNSIGNED NULL` | AssumeRole 目标角色 |
| `idp_session_id` | `VARCHAR(128) NULL` | 上游 SSO 会话 |
| `source_ip` | `VARCHAR(64) NULL` | 来源 IP |
| `user_agent` | `VARCHAR(255) NULL` | 客户端标识 |
| `status` | `ENUM('active','closed','timeout') NULL` | 会话状态 |
| `started_at` | `DATETIME NULL` | 开始时间 |
| `ended_at` | `DATETIME NULL` | 结束时间 |
| `expire_at` | `DATETIME NULL` | 失效时间 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_session_session_id` (`session_id`)
    KEY `idx_iam_session_subject_type_subject_id` (`subject_type`, `subject_id`)

**字段数**：19（与 DDL 一致）

#### A.1.20 `iam_session_policy`

- **表注释**：会话缩权策略快照
- **分域**：凭证与会话
- **职责**：会话缩权快照：基线角色、策略文档、授予 action/resource。
- **主要消费方**：会话期判定
- **关键关系**：session_id；baseline_role_id；policy_doc
- **扩展点**：只能收窄；快照与角色基线解耦

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `session_id` | `BIGINT UNSIGNED NULL` | 会话 ID |
| `baseline_role_id` | `BIGINT UNSIGNED NULL` | 基线角色 ID |
| `policy_doc` | `JSON NULL` | 会话策略快照 |
| `granted_actions` | `JSON NULL` | 放行 Action 集合 |
| `granted_resources` | `JSON NULL` | 放行资源集合 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    KEY `idx_iam_session_policy_session_id` (`session_id`)

**字段数**：13（与 DDL 一致）

### 分域：审批与治理

#### A.1.21 `iam_permission_request`

- **表注释**：权限申请单
- **分域**：审批与治理
- **职责**：权限申请单：申请人、目标、理由、范围、时长、状态、幂等键。
- **主要消费方**：审批流、JIT/break-glass
- **关键关系**：applicant_id；target_type/target_id；idempotency_key
- **扩展点**：目标类型可扩展；duration 控制时效

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `request_no` | `VARCHAR(64) NULL` | 申请单号 |
| `applicant_id` | `BIGINT UNSIGNED NULL` | 申请人 ID |
| `target_type` | `ENUM('role','policy','group') NULL` | 目标类型 |
| `target_id` | `BIGINT UNSIGNED NULL` | 目标 ID |
| `reason` | `VARCHAR(512) NULL` | 申请理由 |
| `request_scope` | `JSON NULL` | 申请范围 |
| `duration` | `INT NULL` | 时长（小时） |
| `status` | `ENUM('submitted','approving','approved','rejected','revoked','expired') NULL` | 单据状态 |
| `current_step` | `INT NULL` | 当前审批节点 |
| `idempotency_key` | `VARCHAR(128) NULL` | 幂等键 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_permission_request_request_no` (`request_no`)
    KEY `idx_iam_permission_request_applicant_id_status` (`applicant_id`, `status`)

**字段数**：18（与 DDL 一致）

#### A.1.22 `iam_approval_record`

- **表注释**：审批记录
- **分域**：审批与治理
- **职责**：审批步骤记录：提交/批准/拒绝/评论/撤销、审批人。
- **主要消费方**：审批证据链、SoD
- **关键关系**：request_id；step_no；approver_id
- **扩展点**：步骤化审批；审批意见

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `request_id` | `BIGINT UNSIGNED NULL` | 申请单 ID |
| `approver_id` | `BIGINT UNSIGNED NULL` | 审批人 ID |
| `step_no` | `INT NULL` | 节点序号 |
| `action` | `ENUM('submit','approve','reject','comment','revoke') NULL` | 审批动作 |
| `comment` | `VARCHAR(512) NULL` | 审批意见 |
| `approved_at` | `DATETIME NULL` | 操作时间 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    KEY `idx_iam_approval_record_request_id` (`request_id`)

**字段数**：14（与 DDL 一致）

#### A.1.23 `iam_audit_log`

- **表注释**：审计日志（ActionTrail 同步）
- **分域**：审批与治理
- **职责**：统一审计查询面：trace、主体、动作、资源、结果、原始事件。
- **主要消费方**：合规、取证、解释面、巡检
- **关键关系**：trace_id；request_id；多索引
- **扩展点**：raw_event 承载链证明；按月分区/归档

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `trace_id` | `VARCHAR(128) NULL` | 链路追踪 ID |
| `subject_type` | `ENUM('user','service','agent','plugin') NULL` | 行为主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `subject_name` | `VARCHAR(128) NULL` | 主体名称快照 |
| `action` | `VARCHAR(128) NULL` | RAM 操作 Action |
| `resource_arn` | `VARCHAR(255) NULL` | 资源 ARN |
| `account_id` | `BIGINT UNSIGNED NULL` | 所属云账号 |
| `region` | `VARCHAR(32) NULL` | 地域 |
| `result` | `ENUM('allow','deny','error') NULL` | 鉴权结果 |
| `source_ip` | `VARCHAR(64) NULL` | 来源 IP |
| `request_id` | `VARCHAR(128) NULL` | 云侧请求 ID |
| `event_time` | `DATETIME NULL` | 事件时间 |
| `raw_event` | `JSON NULL` | 原始事件 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    KEY `idx_iam_audit_log_event_time` (`event_time`)
    KEY `idx_iam_audit_log_subject_type_subject_id` (`subject_type`, `subject_id`)
    KEY `idx_iam_audit_log_action` (`action`)
    KEY `idx_iam_audit_log_result` (`result`)

**字段数**：21（与 DDL 一致）

#### A.1.24 `iam_permission_check`

- **表注释**：权限巡检台账
- **分域**：审批与治理
- **职责**：权限巡检台账：月度/风险/孤儿、问题类型、风险级别、状态。
- **主要消费方**：安全巡检、治理看板
- **关键关系**：check_no 唯一；subject_type/subject_id
- **扩展点**：check_type/issue_type 可扩展；detail JSON

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `check_no` | `VARCHAR(64) NULL` | 巡检单号 |
| `check_type` | `ENUM('monthly','risk','orphan') NULL` | 巡检类型 |
| `subject_type` | `ENUM('user','group','role') NULL` | 主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `issue_type` | `ENUM('over_privilege','orphan','long_lived_ak','mfa_missing','stale_binding') NULL` | 问题类型 |
| `risk_level` | `ENUM('low','medium','high') NULL` | 风险等级 |
| `detail` | `JSON NULL` | 问题明细 |
| `status` | `ENUM('open','fixed','ignored') NULL` | 处理状态 |
| `owner_id` | `BIGINT UNSIGNED NULL` | 责任人 ID |
| `checked_at` | `DATETIME NULL` | 巡检时间 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_permission_check_check_no` (`check_no`)
    KEY `idx_iam_permission_check_status_risk_level` (`status`, `risk_level`)
    KEY `idx_iam_permission_check_subject_type_subject_id` (`subject_type`, `subject_id`)

**字段数**：18（与 DDL 一致）

#### A.1.25 `iam_security_alert`

- **表注释**：高危告警
- **分域**：审批与治理
- **职责**：高危告警：拒绝动作、AK 创建、策略变更、提权、异常登录。
- **主要消费方**：安全运营、通知通道
- **关键关系**：alert_no 唯一；status/level；triggered_at
- **扩展点**：告警类型可扩展；notified_channels JSON

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `alert_no` | `VARCHAR(64) NULL` | 告警单号 |
| `alert_type` | `ENUM('denied_action','ak_created','policy_changed','privilege_escalation','abnormal_login') NULL` | 告警类型 |
| `level` | `ENUM('info','warn','critical') NULL` | 告警级别 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 关联主体 ID |
| `resource_arn` | `VARCHAR(255) NULL` | 关联资源 ARN |
| `detail` | `JSON NULL` | 告警上下文 |
| `status` | `ENUM('firing','ack','resolved') NULL` | 处置状态 |
| `notified_channels` | `JSON NULL` | 通知渠道 |
| `triggered_at` | `DATETIME NULL` | 触发时间 |
| `resolved_at` | `DATETIME NULL` | 解决时间 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_security_alert_alert_no` (`alert_no`)
    KEY `idx_iam_security_alert_status_level` (`status`, `level`)
    KEY `idx_iam_security_alert_triggered_at` (`triggered_at`)

**字段数**：18（与 DDL 一致）

#### A.1.26 `iam_access_review`

- **表注释**：权限复核记录
- **分域**：审批与治理
- **职责**：访问复核：周期、范围、复核人、状态、结论、到期。
- **主要消费方**：季度/年度复核、合规签字
- **关键关系**：review_no 唯一；tenant_id；scope_level/scope_id
- **扩展点**：cycle/result 可扩展；detail JSON

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `review_no` | `VARCHAR(64) NULL` | 复核单号 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0 NULL` | 所属租户 |
| `scope_level` | `ENUM('org','repo','user') NULL` | 复核层级 |
| `scope_id` | `BIGINT UNSIGNED NULL` | 范围对象 ID |
| `reviewer_id` | `BIGINT UNSIGNED NULL` | 复核人 ID |
| `cycle` | `ENUM('monthly','quarterly','annual') NULL` | 复核周期 |
| `status` | `ENUM('pending','reviewing','completed','overdue') NULL` | 复核状态 |
| `result` | `ENUM('approved','removed','expired') NULL` | 复核结论 |
| `due_at` | `DATETIME NULL` | 截止时间 |
| `completed_at` | `DATETIME NULL` | 完成时间 |
| `detail` | `JSON NULL` | 复核明细 |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_access_review_review_no` (`review_no`)
    KEY `idx_iam_access_review_tenant_id_status` (`tenant_id`, `status`)
    KEY `idx_iam_access_review_scope_level_scope_id` (`scope_level`, `scope_id`)

**字段数**：18（与 DDL 一致）

### 分域：资源台账

#### A.1.27 `iam_cloud_resource`

- **表注释**：云资源台账
- **分域**：资源台账
- **职责**：云资源台账：ARN、类型、账号、区域、归属主体、标签。
- **主要消费方**：resource 策略、资产审计
- **关键关系**：resource_arn 唯一；account_id；owner_subject_id
- **扩展点**：tags JSON；资源类型可扩展

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `resource_arn` | `VARCHAR(255) NULL` | 资源 ARN |
| `resource_type` | `VARCHAR(64) NULL` | 资源类型 |
| `resource_name` | `VARCHAR(128) NULL` | 资源名称 |
| `account_id` | `BIGINT UNSIGNED NULL` | 所属云账号 |
| `region` | `VARCHAR(32) NULL` | 地域 |
| `owner_subject_id` | `BIGINT UNSIGNED NULL` | 归属主体 |
| `tags` | `JSON NULL` | 标签 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_cloud_resource_resource_arn` (`resource_arn`)
    KEY `idx_iam_cloud_resource_account_id_resource_type` (`account_id`, `resource_type`)

**字段数**：15（与 DDL 一致）

### 分域：生命周期

#### A.1.28 `iam_identity_lifecycle_event`

- **表注释**：身份生命周期事件
- **分域**：生命周期
- **职责**：身份生命周期事件：入职/转岗/离职/停用/恢复、前后角色、生效/处理状态。
- **主要消费方**：生命周期撤销、审计、同步
- **关键关系**：event_no 唯一；subject_type/subject_id；status
- **扩展点**：事件类型可扩展；前后角色 JSON 快照

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `event_no` | `VARCHAR(64) NULL` | 事件单号 |
| `subject_type` | `ENUM('user','role') NULL` | 主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `event_type` | `ENUM('join','transfer','leave','suspend','reactivate') NULL` | 事件类型 |
| `source` | `ENUM('hr','idp','manual') NULL` | 来源 |
| `before_role_ids` | `JSON NULL` | 变更前角色集合 |
| `after_role_ids` | `JSON NULL` | 变更后角色集合 |
| `effective_at` | `DATETIME NULL` | 生效时间 |
| `processed_at` | `DATETIME NULL` | 处理完成时间 |
| `status` | `ENUM('pending','processed','failed','reverted') NULL` | 处理状态 |
| `operator` | `VARCHAR(64) NULL` | 触发主体 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_identity_lifecycle_event_event_no` (`event_no`)
    KEY `idx_iam_identity_lifecycle_event_subject_type_subject_id` (`subject_type`, `subject_id`)
    KEY `idx_iam_identity_lifecycle_event_status` (`status`)

**字段数**：19（与 DDL 一致）

### 分域：权限快照

#### A.1.29 `iam_permission_snapshot`

- **表注释**：有效权限快照
- **分域**：权限快照
- **职责**：有效权限快照：动作/资源/来源绑定、基线角色、版本、有效期。
- **主要消费方**：判定加速、explain、回收分析
- **关键关系**：snapshot_id 唯一；tenant_id；subject_type/subject_id
- **扩展点**：过期即 deny；来源绑定可回溯

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `snapshot_id` | `VARCHAR(128) NULL` | 快照标识 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0 NULL` | 所属租户 |
| `subject_type` | `ENUM('user','group','role') NULL` | 主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `effective_actions` | `JSON NULL` | 放行 Action 集合 |
| `effective_resources` | `JSON NULL` | 放行资源集合 |
| `source_bindings` | `JSON NULL` | 来源绑定回溯 |
| `baseline_role_id` | `BIGINT UNSIGNED NULL` | 基线角色 ID |
| `valid_from` | `DATETIME NULL` | 生效时间 |
| `expire_at` | `DATETIME NULL` | 失效时间 |
| `snapshot_version` | `INT NULL` | 快照版本 |
| `status` | `ENUM('active','stale','expired') NULL` | 快照状态 |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_permission_snapshot_snapshot_id` (`snapshot_id`)
    KEY `idx_iam_permission_snapshot_tenant_id_subject_type_subject_id` (`tenant_id`, `subject_type`, `subject_id`)
    KEY `idx_iam_permission_snapshot_expire_at` (`expire_at`)

**字段数**：19（与 DDL 一致）

### 分域：仓库成员授权

#### A.1.30 `iam_repo_member`

- **表注释**：仓库成员授权
- **分域**：仓库成员授权
- **职责**：仓库成员授权：多态主体、角色、来源、继承、有效期、条件。
- **主要消费方**：仓库授权判定、同步
- **关键关系**：repo_id；subject_type/subject_id；source/inherited_from_id
- **扩展点**：source 三种；条件 JSON；有效期

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `repo_id` | `BIGINT UNSIGNED NULL` | 仓库 ID |
| `subject_type` | `ENUM('user','group','role') NULL` | 主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `role` | `ENUM('owner','maintainer','developer','reporter','guest') NULL` | 角色档位 |
| `source` | `ENUM('direct','group_inherited','org_inherited') NULL` | 授权来源 |
| `inherited_from_id` | `BIGINT UNSIGNED NULL` | 继承来源 ID |
| `valid_from` | `DATETIME NULL` | 生效时间 |
| `valid_to` | `DATETIME NULL` | 失效时间 |
| `condition_json` | `JSON NULL` | 附加条件 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_repo_member_repo_id_subject_type_subject_id` (`repo_id`, `subject_type`, `subject_id`)
    KEY `idx_iam_repo_member_subject_type_subject_id` (`subject_type`, `subject_id`)

**字段数**：17（与 DDL 一致）

#### A.1.31 `iam_repo_group_member`

- **表注释**：分组级成员授权
- **分域**：仓库成员授权
- **职责**：分组级成员授权：多态主体、角色、来源、继承、有效期、条件。
- **主要消费方**：分组继承判定、同步
- **关键关系**：group_id；subject_type/subject_id；source/inherited_from_id
- **扩展点**：分组继承；条件 JSON；有效期

| 字段 | 类型/约束 | 注释 |
|------|-----------|------|
| `id` | `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT` | 主键 |
| `group_id` | `BIGINT UNSIGNED NULL` | 仓库分组 ID |
| `subject_type` | `ENUM('user','group','role') NULL` | 主体类型 |
| `subject_id` | `BIGINT UNSIGNED NULL` | 主体 ID |
| `role` | `ENUM('owner','maintainer','developer','reporter','guest') NULL` | 角色档位 |
| `source` | `ENUM('direct','group_inherited','org_inherited') NULL` | 授权来源 |
| `inherited_from_id` | `BIGINT UNSIGNED NULL` | 继承来源 ID |
| `valid_from` | `DATETIME NULL` | 生效时间 |
| `valid_to` | `DATETIME NULL` | 失效时间 |
| `condition_json` | `JSON NULL` | 附加条件 |
| `tenant_id` | `BIGINT UNSIGNED NOT NULL DEFAULT 0` | 租户 ID |
| `version` | `INT NOT NULL DEFAULT 0` | 乐观锁版本号 |
| `deleted` | `TINYINT NOT NULL DEFAULT 0` | 逻辑删除标记 |
| `created_at` | `DATETIME NULL` | 创建时间 |
| `updated_at` | `DATETIME NULL` | 更新时间 |
| `created_by` | `VARCHAR(64) NULL` | 创建主体 |
| `updated_by` | `VARCHAR(64) NULL` | 更新主体 |

**主键 / 唯一键 / 索引（取自 DDL）**：

    PRIMARY KEY (`id`)
    UNIQUE KEY `uk_iam_repo_group_member_group_id_subject_type_subject_id` (`group_id`, `subject_type`, `subject_id`)
    KEY `idx_iam_repo_group_member_subject_type_subject_id` (`subject_type`, `subject_id`)

**字段数**：17（与 DDL 一致）

## A.2 核对说明

- 31 张表全部来自用户 DDL，未增删表、字段、索引；字段 504、二级索引 67 与解析结果一致。
- 所有表 `ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`，表注释逐字保留。
- `iam_permission_snapshot.tenant_id` 与 `iam_access_review.tenant_id` 的 `NOT NULL DEFAULT 0 NULL` 冲突已在主文档 §7.1 给出结论：按 `NOT NULL DEFAULT 0` 生效，尾部 `NULL` 视为笔误。
- `iam_tenant.tenant_id` 在其自身表内的语义已在主文档 §7.2 给出结论：固定为自身 `id`，父租户用 `parent_tenant_id`。
- 31 张表均未声明物理外键；关系由应用层与校验任务保证（主文档 §6.3）。

