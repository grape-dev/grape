"""authz 域 · 授权真源表结构（grape_t_auth_* · 9 张业务表 + 1 张迁移台账）。

口径（与 permission-model-v2.md 对齐）：
- 表名统一 `grape_t_auth_` 前缀；
- 主键 VARCHAR(36)，应用侧生成 UUID，禁自增；
- 时间列用 DOUBLE（epoch 秒），仅用于审计与 binding 有效期；
- **subject 不存 valid_until**（M13：凭据有效期归认证侧）；
- 无物理外键，靠唯一索引 + 应用层保证。

DDL 语句同时兼容 SQLite（本地/测试）与 MySQL（部署）：MySQL 执行时逐条追加
`ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`，SQLite 不加。
"""

from __future__ import annotations

MIGRATIONS_TABLE = "grape_t_auth_schema_migrations"

DDL_STATEMENTS: list[str] = [
    # 主体（3 种 kind + 归属属性，无时间维度）
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_subject (
      id            VARCHAR(36)  NOT NULL,
      kind          VARCHAR(16)  NOT NULL,
      external_ref  VARCHAR(128) NOT NULL,
      status        VARCHAR(16)  NOT NULL DEFAULT 'active',
      accountable   VARCHAR(128) NOT NULL DEFAULT '',
      origin        VARCHAR(16)  NOT NULL DEFAULT 'system',
      PRIMARY KEY (id),
      UNIQUE (external_ref),
      CHECK (kind IN ('human','agent','service')),
      CHECK (status IN ('active','disabled'))
    )
    """,
    # 权限包：选择器 + 版本；不带 scope（M8 / M14）
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_bundle (
      id         VARCHAR(36) NOT NULL,
      code       VARCHAR(64) NOT NULL,
      selector   TEXT        NULL,
      version    INTEGER     NOT NULL DEFAULT 1,
      is_system  INTEGER     NOT NULL DEFAULT 1,
      org_id     VARCHAR(64) NOT NULL DEFAULT '',
      PRIMARY KEY (id),
      UNIQUE (org_id, code)
    )
    """,
    # 静态能力清单（选择器包可作展开缓存）
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_bundle_capability (
      bundle_id       VARCHAR(36)  NOT NULL,
      capability_code VARCHAR(128) NOT NULL,
      PRIMARY KEY (bundle_id, capability_code)
    )
    """,
    # 能力目录：唯一授权单位
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_capability (
      code                VARCHAR(128) NOT NULL,
      domain              VARCHAR(16)  NOT NULL,
      resource            VARCHAR(64)  NOT NULL,
      action              VARCHAR(32)  NOT NULL,
      mutating            INTEGER      NOT NULL DEFAULT 1,
      requires_credential VARCHAR(128) NOT NULL DEFAULT 'any',
      lifecycle           VARCHAR(16)  NOT NULL DEFAULT 'active',
      min_tier            VARCHAR(16)  NULL,
      module              VARCHAR(64)  NOT NULL DEFAULT '',
      PRIMARY KEY (code),
      CHECK (domain IN ('platform','org','repo','self','global')),
      CHECK (lifecycle IN ('draft','active','deprecated','retired'))
    )
    """,
    # 绑定：主体 × 包 × scope + 减项 + 有效期
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_binding (
      id               VARCHAR(36)  NOT NULL,
      subject_id       VARCHAR(36)  NOT NULL,
      bundle_id        VARCHAR(36)  NOT NULL,
      scope_ref        VARCHAR(255) NOT NULL,
      exclusions       TEXT         NULL,
      template_version INTEGER      NOT NULL DEFAULT 1,
      caps_snapshot    TEXT         NULL,
      granted_by       VARCHAR(64)  NOT NULL DEFAULT '',
      status           VARCHAR(16)  NOT NULL DEFAULT 'active',
      valid_from       DOUBLE       NOT NULL,
      valid_until      DOUBLE       NULL,
      revoked_at       DOUBLE       NULL,
      active_flag      INTEGER      NULL,
      PRIMARY KEY (id),
      UNIQUE (subject_id, bundle_id, scope_ref, active_flag),
      CHECK (status IN ('active','revoked')),
      CHECK (valid_until IS NULL OR valid_until >= valid_from)
    )
    """,
    # 显式拒绝：五域生效，命中即短路
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_deny_rule (
      id              VARCHAR(36)  NOT NULL,
      scope_ref       VARCHAR(255) NOT NULL,
      capability_code VARCHAR(128) NOT NULL,
      subject_id      VARCHAR(36)  NOT NULL DEFAULT '',
      reason          VARCHAR(255) NOT NULL DEFAULT '',
      PRIMARY KEY (id)
    )
    """,
    # 组织仓库投影（真源在 grape 的 managed_repos，D25）
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_org_repo (
      org_id       VARCHAR(64)  NOT NULL,
      repo_key     VARCHAR(255) NOT NULL,
      default_read INTEGER      NOT NULL DEFAULT 0,
      PRIMARY KEY (org_id, repo_key)
    )
    """,
    # 键值元数据：binding_version / org_default:<org>
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_meta (
      k VARCHAR(128) NOT NULL,
      v VARCHAR(255) NOT NULL,
      PRIMARY KEY (k)
    )
    """,
    # 判定流水（append-only）
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_decision_log (
      id              VARCHAR(36)  NOT NULL,
      ts              DOUBLE       NOT NULL,
      actor_id        VARCHAR(36)  NOT NULL DEFAULT '',
      subject_id      VARCHAR(36)  NOT NULL,
      capability      VARCHAR(128) NOT NULL,
      scope_ref       VARCHAR(255) NOT NULL,
      task_id         VARCHAR(64)  NOT NULL DEFAULT '',
      credential_kind VARCHAR(32)  NOT NULL DEFAULT '',
      allow           INTEGER      NOT NULL,
      reason          VARCHAR(48)  NOT NULL,
      matched         VARCHAR(255) NOT NULL DEFAULT '',
      PRIMARY KEY (id)
    )
    """,
    # 迁移台账（独立库，独立台账）
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_schema_migrations (
      version    VARCHAR(16)  NOT NULL,
      name       VARCHAR(128) NOT NULL,
      applied_at DOUBLE       NOT NULL,
      PRIMARY KEY (version)
    )
    """,
]

# 索引单独列（MySQL 与 SQLite 语法一致）
INDEX_STATEMENTS: list[str] = [
    "CREATE INDEX IF NOT EXISTS idx_auth_bind_subject ON grape_t_auth_binding (subject_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_auth_bind_scope ON grape_t_auth_binding (scope_ref, status)",
    "CREATE INDEX IF NOT EXISTS idx_auth_deny_scope ON grape_t_auth_deny_rule (scope_ref, capability_code)",
    "CREATE INDEX IF NOT EXISTS idx_auth_dl_subject ON grape_t_auth_decision_log (subject_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_auth_dl_scope ON grape_t_auth_decision_log (scope_ref, ts)",
    "CREATE INDEX IF NOT EXISTS idx_auth_dl_reason ON grape_t_auth_decision_log (reason, ts)",
]

# MySQL 不支持 `CREATE INDEX IF NOT EXISTS`：执行器在 MySQL 侧逐条忽略 1061（重复索引）。
MYSQL_INDEX_DUPLICATE_ERRNO = 1061