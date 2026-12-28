
from __future__ import annotations

DDL_STATEMENTS: list[str] = [
    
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
    
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_bundle_capability (
      bundle_id       VARCHAR(36)  NOT NULL,
      capability_code VARCHAR(128) NOT NULL,
      PRIMARY KEY (bundle_id, capability_code)
    )
    """,
    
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
      layer            VARCHAR(16)  NULL,
      revoked_at       DOUBLE       NULL,
      active_flag      INTEGER      NULL,
      PRIMARY KEY (id),
      UNIQUE (subject_id, bundle_id, scope_ref, active_flag),
      CHECK (status IN ('active','revoked')),
      CHECK (valid_until IS NULL OR valid_until >= valid_from)
    )
    """,
    
    
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_meta (
      k VARCHAR(128) NOT NULL,
      v VARCHAR(255) NOT NULL,
      PRIMARY KEY (k)
    )
    """,
    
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
    
    """
    CREATE TABLE IF NOT EXISTS grape_t_auth_vcs_snapshot (
      user_id     VARCHAR(64)  NOT NULL,
      repo_key    VARCHAR(160) NOT NULL,
      state       VARCHAR(16)  NOT NULL DEFAULT '',
      role        VARCHAR(32)  NOT NULL DEFAULT '',
      captured_at VARCHAR(32)  NOT NULL DEFAULT '',
      PRIMARY KEY (user_id, repo_key)
    )
    """,
]


INDEX_STATEMENTS: list[str] = [
    "CREATE INDEX IF NOT EXISTS idx_auth_bind_subject ON grape_t_auth_binding (subject_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_auth_bind_scope ON grape_t_auth_binding (scope_ref, status)",
    "CREATE INDEX IF NOT EXISTS idx_auth_dl_subject ON grape_t_auth_decision_log (subject_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_auth_dl_scope ON grape_t_auth_decision_log (scope_ref, ts)",
    "CREATE INDEX IF NOT EXISTS idx_auth_dl_reason ON grape_t_auth_decision_log (reason, ts)",
]


MYSQL_INDEX_DUPLICATE_ERRNO = 1061
MYSQL_DROP_UNKNOWN_TABLE_ERRNO = 1051
MYSQL_DROP_DENIED_ERRNO = 1142
MYSQL_DUPLICATE_COLUMN_ERRNO = 1060
