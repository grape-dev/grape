import hashlib
import inspect
import json, os, re, threading, uuid
import time as _time_mod
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Callable, List, Optional

from src.domains.insight.schema_ddl import (
    _MERGE_GATE_LOG_DDL,
    _REPO_CREDENTIALS_DDL,
    _API_LATENCY_LOG_DDL,
    _OBS_LLM_USAGE_DDL,
    _OBS_LLM_USAGE_ARCHIVE_DDL,
    _OBS_ALERT_DDL,
    _OBS_ALERT_EVENTS_DDL,
    _OBS_RUNTIME_SAMPLES_DDL,
    _OBS_METRIC_ROLLUP_DDL,
    _OBS_SLO_DDL,
    _OBS_SLO_SNAPSHOTS_DDL,
    _OBS_LOG_DDL,
    _OBS_LOG_SIGNATURES_DDL,
    OBS_REPO_PIPELINE_SNAPSHOT_DDL,
    _OBS_WEBHOOK_REJECTS_DDL,
    _OBS_DASHBOARD_LAYOUTS_DDL,
    _OBS_RUNTIME_CREDENTIAL_REJECTS_DDL,
    _OBS_INCIDENT_WINDOWS_DDL,
    _OBS_INCIDENT_ISSUES_DDL,
    _OBS_BROKER_CTRL_DDL,
    _OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL,
)

from src.domains.insight.track.ddl import OBS_TRACK_DDL_LIST
from src.domains.mgmt.schema_ddl import (
    _EVENT_ROUTE_CONFIG_DDL,
    _PATROL_FINDINGS_DDL,
    _REPO_HOST_FAILURES_DDL,
    _SCHEMA_MIGRATIONS_DDL,
    _FEISHU_ONBOARD_TASK_DDL,
    _PIPELINE_INSTANCES_DDL,
    _AGENT_SHARED_KNOWLEDGE_DDL,
    _SCENE_KNOWLEDGE_REF_DDL,
    _SCENE_KNOWLEDGE_REF_MYSQL_DDL,
    _EVENT_ACTION_FILTER_DDL,
    _PIPELINE_SCENE_DDL,
    _FEATURED_TEMPLATES_DDL,
    _LOGIN_WHITELIST_DDL,
    _SKILL_CATEGORY_DDL,
    _CATEGORY_DICT_DDL,
    _SCENE_MARKET_DDL,
    _SCENE_LIKES_DDL,
    _SCENE_SKILL_REF_DDL,
    _SKILL_LIKES_DDL,
    _UPLOADED_FILES_DDL,
    _AUTOPILOT_TASKS_DDL,
    _AUTOPILOT_SUBSCRIPTIONS_DDL,
    _ADMIN_ACCOUNTS_TABLE_DDL,
    _ORGANIZATION_DDL,
    _ORG_MEMBER_DDL,
    _ORG_INVITATION_DDL,
    _GRAPE_ACCOUNTS_DDL,
    _EXTERNAL_IDENTITIES_DDL,
    _VERIFICATION_CODES_DDL,
    _AUDIT_LOGS_DDL,
    _SIGNUP_WHITELIST_DDL,
    _LOGIN_FAILURES_DDL,
    _CREDENTIAL_REVEAL_LOG_DDL,
    _EXCHANGE_CODES_DDL,
    _BINDING_TICKETS_DDL,
    _BETA_APPLY_EMAIL_DDL,
    _COMMUNITY_DDL,
    _COMMUNITY_COMMENTS_DDL,
    _COMMUNITY_LIKES_DDL,
    CHANNEL_TABLE_DDL,
    _NOTIFY_PREF_DDL,
    _ORG_DISPATCH_DDL,
    _ORG_DISPATCH_TARGET_DDL,
    _ORG_DISPATCH_AGGREGATE_DDL,
    _ORG_DISPATCH_CLOSURE_DDL,
    _ORG_DISPATCH_COMMENT_OUTBOX_DDL,
    _ORG_CONTEXT_SNAPSHOT_DDL,
    _ORG_CONTEXT_DDL,
    _INSTALL_HOSTS_DDL,
    _INSTALL_RECORDS_DDL,
    _INSTALL_RECORDS_IDX_DDL,
    _INSTALL_RECORDS_STATUS_IDX_DDL,
)
from src.domains.mgmt.scene_market_detail_schema import (
    _SCENE_PRACTICE_DDL,
    _SCENE_WISH_DDL,
    _SCENE_COMMENT_DDL,
)
from src.domains.runtime.migrations.ensure_distributed_locks_table import (
    MIGRATION as _M_DISTRIBUTED_LOCKS,
)
from src.domains.runtime.schema_ddl import (
    _EVENTS_TABLE_DDL,
    _EVENT_SKIPPED_DDL,
    _SERIAL_PR_RELEASES_DDL,
    _AGENT_SESSIONS_TABLE_DDL,
    _AGENT_TYPE_DDL,
    _SKILL_DDL,
    _SKILL_VERSION_DDL,
    _SKILL_FILE_DDL,
    _SKILL_COMMENT_DDL,
    _META_TABLE_DDL,
    _AGENT_RUNTIMES_DDL,
    _CHAT_CONVERSATIONS_DDL,
    _CHAT_MESSAGES_DDL,
    _GLOBAL_IM_BOT_CONFIG_DDL,
    _IM_INSTANCE_DDL,
    _CHANNEL_HEALTH_DDL,
    _VOD_CONVERSATIONS_DDL,
    _ISSUE_DDL,
    _AGENT_TASKS_DDL,
    _TASK_MESSAGES_DDL,
    _AGENT_TYPE_RUNTIME_POOL_DDL,
    _RUNTIME_CREDENTIALS_DDL,
    _RUNTIME_CREDENTIAL_REPOS_DDL,
    _ISSUE_STATE_DDL,
    _ISSUE_AGENT_SESSION_DDL,
    _EVENT_THREAD_DDL,
    _ENGINE_CAPABILITIES_DDL,
    _SCENE_CATEGORY_DDL,
    _SCENE_ENGINE_DETACH_LOG_DDL,
    _ENGINE_LIFECYCLE_AUDIT_DDL,
    _DISTRIBUTED_LOCKS_DDL,
    _BRANCH_GUARD_STATE_DDL,
    _AUTOPILOT_EXECUTIONS_DDL,
    _AUTOPILOT_PAYLOAD_GUARD_DDL,
    _EVENT_AGENT_LOGS_DDL,
    _EVENT_AGENT_LOGS_BACKUP_DDL,
    _CUL_DDL,
    _SC_DDL,
    _TAKEOVER_SESSIONS_DDL,
    _WEBHOOK_INBOX_DDL,
    _PR_ISSUE_AUTO_CLOSE_DDL,
    _FOLDED_TERMINAL_DDL,
    _AGENT_TASK_COMMIT_BINDINGS_DDL,
    _PR_FAILURE_DISPOSITION_DDL,
    _PR_INTERVENTION_TICKET_DDL,
    # Issue #6859：逐 (repo, PR) 审查锚点（最近被审 head 持久化）
    _PR_REVIEW_ANCHOR_DDL,
    # Issue #7705：任务引擎会话（task 单活跃会话 + lease 归属）
    _TASK_ENGINE_SESSIONS_DDL,
)

from src.domains.mgmt import migrations_ddl as mgmt_mig
from src.domains.mgmt.admin.db import DEFAULT_ADMIN_PASSWORD
from src.domains.runtime import migrations_ddl as runtime_mig
from src.kernel.agent_roles import role_to_legacy
from src.domains.runtime.event_terminal import TERMINAL_EVENT_STATUSES as _TERMINAL_EVENT_STATUSES
from src.domains.insight import migrations_ddl as insight_mig
from src.kernel.session_manager import db, db_lock
from src.kernel.config import log
from src.kernel import ddl_safety as _ddl_safety


_AGENT_TYPE_CONFIG_DDL = """
CREATE TABLE IF NOT EXISTS agent_type_config (
    agent_type TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    description TEXT DEFAULT '',
    default_backend TEXT DEFAULT 'opencode',
    icon TEXT DEFAULT '',
    order_num INTEGER DEFAULT 0,
    parent_agent_type TEXT DEFAULT '',
    skill_path TEXT DEFAULT '',
    subscribe_events MEDIUMTEXT DEFAULT '[]',
    created_at TEXT DEFAULT (datetime('now'))
)
"""


_BACKEND_AGENTS_DDL = """
CREATE TABLE IF NOT EXISTS backend_agents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    display_name TEXT DEFAULT '',
    installed INTEGER DEFAULT 0,
    cli_path TEXT DEFAULT '',
    version TEXT DEFAULT '',
    healthy INTEGER DEFAULT 0,
    pip_package TEXT DEFAULT '',
    scope TEXT DEFAULT 'global',
    owner_id TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (name, scope, owner_id)
)
"""








_PLUGIN_CREDENTIAL_VAULT_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_credential_vault (
    id         TEXT PRIMARY KEY,
    ref        TEXT NOT NULL UNIQUE,         -- 引用编号（句柄 = vault://cred/<ref>）
    plugin_id  TEXT NOT NULL DEFAULT '',
    name       TEXT NOT NULL,                -- 凭据名（密钥命名约定，如 HWCLOUD_AK）
    secret     TEXT NOT NULL DEFAULT '',     -- 明文（唯一持明文列）
    owner_id   TEXT DEFAULT '',              -- 归属（scope:scope_key，审计溯源）
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE (plugin_id, name, owner_id)
)
"""


_PLUGIN_REGISTRY_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_registry (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,  -- 插件唯一名（小写字母/数字/连字符）
    scope       TEXT NOT NULL DEFAULT 'org',  -- 安装归属：org（全量）/ repo（本仓）/ user（本人）
    owner_id    TEXT NOT NULL DEFAULT '',     -- repo 档=repo_key；user 档=user_id；org 档=''
    version     TEXT DEFAULT '1.0.0',
    display_name TEXT DEFAULT '',
    description TEXT DEFAULT '',
    author      TEXT DEFAULT '',
    credentials_json TEXT DEFAULT '[]',   -- 凭据声明 [{key,label,required}]（plugin.json credentials）
    bundled_skills_json TEXT DEFAULT '[]', -- 捆绑技能声明 [{skill_name,display_name,description,agent_type}]（plugin.json bundled_skills，#1089 挂点⑤）
    status      TEXT DEFAULT 'installed',
    source      TEXT DEFAULT 'market',
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (name, scope, owner_id)
)
"""

_PLUGIN_SKILL_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_skill (
    plugin_id  TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    created_by_plugin INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (plugin_id, skill_name)
)
"""

_PLUGIN_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    version       TEXT DEFAULT '1.0.0',
    display_name  TEXT DEFAULT '',
    description   TEXT DEFAULT '',
    manifest      MEDIUMTEXT DEFAULT '{}',      -- manifest.json 全文 JSON（详情展示/审计）
    manifest_hash VARCHAR(64) DEFAULT '',       -- manifest sha256（变更检测）
    category_id   TEXT DEFAULT '',
    author        VARCHAR(64) DEFAULT '',
    like_count    INTEGER DEFAULT 0,
    object_key    VARCHAR(512) DEFAULT '',      -- 插件包对象键（OBS/local）
    content_hash  VARCHAR(64) DEFAULT '',       -- 插件包 zip sha256
    namespace_owner VARCHAR(64) DEFAULT '',     -- @owner 命名空间归属账号（B2 #1085；@owner 名=命名空间主，存量行迁移回填=现存发布者，新上传裸名=空开放轨）
    source_repo   VARCHAR(191) DEFAULT '',      -- Issue #1798：来源仓库声明（owner/repo，来源一致性门控回写）
    source_ref    VARCHAR(40) DEFAULT '',       -- Issue #1798：来源 HEAD commit sha（40 位）
    source_content_hash VARCHAR(64) DEFAULT '', -- Issue #1798：来源 canonical 树指纹（版本回溯）
    scope         VARCHAR(32) DEFAULT 'user',   -- official/user/repo 三态可见性
    owner_id      TEXT DEFAULT '',              -- user_id（user scope）/ repo_key（repo scope）
    created_by    VARCHAR(64) DEFAULT '',
    status        VARCHAR(16) DEFAULT 'active', -- active/superseded/revoked（#1799 软删+版本生效三态；superseded=版本族历史，revoked=软删台账）
    certification VARCHAR(16) DEFAULT 'none',   -- 认证位：none|official（B2 #1085，D5 双轨）
    org_id        INTEGER DEFAULT 0,            -- 组织隔离维度（#2423 M2b 插件格子配套/#2544 exec 按 org 选格）
    certified_by  VARCHAR(64) DEFAULT '',       -- 认证操作人（管理端）
    certified_at  TEXT DEFAULT '',              -- 最近标记时间
    revoked_at    TEXT DEFAULT '',              -- 最近撤销时间
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at    TEXT DEFAULT (datetime('now')),
    UNIQUE (name, version, scope, owner_id)
)
"""

_PLUGIN_LIKES_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_likes (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    plugin_id   TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (user_id, plugin_id)
)
"""

_PLUGIN_CATEGORY_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_category (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    slug        VARCHAR(64) NOT NULL,
    icon        TEXT DEFAULT '',
    order_num   INTEGER DEFAULT 0,
    is_active   INTEGER DEFAULT 1,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (name),
    UNIQUE (slug)
)
"""

_PLUGIN_CERTIFICATION_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_certification_audit (
    id          TEXT PRIMARY KEY,
    plugin_id   TEXT NOT NULL,
    action      VARCHAR(16) DEFAULT '',       -- certify | revoke
    operator    VARCHAR(64) DEFAULT '',       -- 管理端操作人
    detail      TEXT DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now'))
)
"""

_PLUGIN_CONFIG_OVERLAYS_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_config_overlays (
    id          TEXT PRIMARY KEY,
    scope       TEXT NOT NULL,               -- org/personal/repo/node/task
    scope_key   TEXT NOT NULL,               -- 层内主体：org id / user id / repo key / node id / task id
    plugin_id   TEXT NOT NULL,               -- 插件标识
    config_json TEXT NOT NULL DEFAULT '{}',  -- 该层差异覆盖（仅写差异项）
    updated_by  TEXT DEFAULT '',
    -- 注意：datetime('now') 经 mysql_compat 翻译后为数据库服务器本地时间
    --（见本文件时间基准告警），跨时区比较类读取需统一时区约定
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (scope, scope_key, plugin_id)
)
"""


_PLUGIN_CALL_LOGS_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_call_logs (
    id          TEXT PRIMARY KEY,
    dedup_key   TEXT NOT NULL UNIQUE,
    ts          TEXT NOT NULL,
    plugin      TEXT DEFAULT '',
    command     TEXT DEFAULT '',
    adapter     TEXT DEFAULT '',
    duration_ms INTEGER DEFAULT 0,
    exit_code   INTEGER DEFAULT 0,
    outcome     TEXT NOT NULL DEFAULT 'success',
    runtime_id  INTEGER DEFAULT 0,
    task_id     TEXT DEFAULT '',
    repo_key    TEXT DEFAULT '',
    error_json  TEXT DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now'))
)
"""

from src.domains.mgmt.auth.credential_cell import (
    OV_CREDENTIAL_CELLS_DDL as _OV_CREDENTIAL_CELLS_DDL,
    OV_CREDENTIAL_REVOCATIONS_DDL as _OV_CREDENTIAL_REVOCATIONS_DDL,
)

_NEW_TABLES = [
    ("grape_t_plugin_credential_vault", _PLUGIN_CREDENTIAL_VAULT_DDL),
    ("grape_t_plugin_registry", _PLUGIN_REGISTRY_DDL),
    ("grape_t_plugin_skill", _PLUGIN_SKILL_DDL),
    ("plugin", _PLUGIN_TABLE_DDL),
    ("grape_t_plugin_call_logs", _PLUGIN_CALL_LOGS_DDL),
    ("grape_t_plugin_likes", _PLUGIN_LIKES_DDL),
    ("grape_t_plugin_category", _PLUGIN_CATEGORY_DDL),
    ("grape_t_plugin_certification_audit", _PLUGIN_CERTIFICATION_AUDIT_DDL),
    ("grape_t_plugin_config_overlays", _PLUGIN_CONFIG_OVERLAYS_DDL),
    ("grape_t_ov_credential_cells", _OV_CREDENTIAL_CELLS_DDL),
    ("grape_t_ov_credential_cell_revocations", _OV_CREDENTIAL_REVOCATIONS_DDL),
    ("admin_accounts", _ADMIN_ACCOUNTS_TABLE_DDL),
    ("meta", _META_TABLE_DDL),
    ("grape_t_patrol_findings", _PATROL_FINDINGS_DDL),
    ("grape_t_merge_gate_log", _MERGE_GATE_LOG_DDL),
    ("grape_t_schema_migrations", _SCHEMA_MIGRATIONS_DDL),
    ("agent_runtimes", _AGENT_RUNTIMES_DDL),
    ("agent_tasks", _AGENT_TASKS_DDL),
    ("task_messages", _TASK_MESSAGES_DDL),
    ("agent_type_runtime_pool", _AGENT_TYPE_RUNTIME_POOL_DDL),
    ("runtime_credentials", _RUNTIME_CREDENTIALS_DDL),
    ("grape_t_runtime_credential_repos", _RUNTIME_CREDENTIAL_REPOS_DDL),
    ("issue_state", _ISSUE_STATE_DDL),
    ("pipeline_instances", _PIPELINE_INSTANCES_DDL),
    ("issue_agent_session", _ISSUE_AGENT_SESSION_DDL),
    ("events", _EVENTS_TABLE_DDL),
    ("grape_t_webhook_inbox", _WEBHOOK_INBOX_DDL),
    ("event_skipped", _EVENT_SKIPPED_DDL),
    ("grape_t_serial_pr_releases", _SERIAL_PR_RELEASES_DDL),
    ("engine_capabilities", _ENGINE_CAPABILITIES_DDL),
    ("event_action_filter", _EVENT_ACTION_FILTER_DDL),
    ("chat_conversations", _CHAT_CONVERSATIONS_DDL),
    ("chat_messages", _CHAT_MESSAGES_DDL),
    ("devops_agent_session", _AGENT_SESSIONS_TABLE_DDL),
    ("event_route_config", _EVENT_ROUTE_CONFIG_DDL),
    ("agent_type", _AGENT_TYPE_DDL),
    ("skill", _SKILL_DDL),
    ("grape_t_skill_version", _SKILL_VERSION_DDL),
    ("grape_t_skill_file", _SKILL_FILE_DDL),
    ("grape_t_skill_comment", _SKILL_COMMENT_DDL),
    ("grape_im_instance", _IM_INSTANCE_DDL),
    ("grape_t_channel_health", _CHANNEL_HEALTH_DDL),
    ("global_im_bot_config", _GLOBAL_IM_BOT_CONFIG_DDL),
    ("feishu_onboard_task", _FEISHU_ONBOARD_TASK_DDL),
    ("vod_conversations", _VOD_CONVERSATIONS_DDL),
    ("issue", _ISSUE_DDL),
    ("event_thread", _EVENT_THREAD_DDL),
    ("agent_shared_knowledge", _AGENT_SHARED_KNOWLEDGE_DDL),
    ("scene_knowledge_ref", _SCENE_KNOWLEDGE_REF_DDL),
    ("bot_seen_messages", """
CREATE TABLE IF NOT EXISTS bot_seen_messages (
    app_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    seen_at REAL NOT NULL,
    PRIMARY KEY (app_id, message_id)
)"""),
    ("devops_pipeline_scene", _PIPELINE_SCENE_DDL),
    ("featured_templates", _FEATURED_TEMPLATES_DDL),
    ("login_whitelist", _LOGIN_WHITELIST_DDL),
    ("scene_category", _SCENE_CATEGORY_DDL),
    ("grape_t_category_dict", _CATEGORY_DICT_DDL),
    ("scene_market", _SCENE_MARKET_DDL),
    ("scene_likes", _SCENE_LIKES_DDL),
    ("grape_t_scene_practice", _SCENE_PRACTICE_DDL),
    ("grape_t_scene_wish", _SCENE_WISH_DDL),
    ("grape_t_scene_comment", _SCENE_COMMENT_DDL),
    ("scene_skill_ref", _SCENE_SKILL_REF_DDL),
    ("scene_engine_detach_log", _SCENE_ENGINE_DETACH_LOG_DDL),
    ("grape_t_engine_lifecycle_audit", _ENGINE_LIFECYCLE_AUDIT_DDL),
    ("skill_likes", _SKILL_LIKES_DDL),
    ("skill_category", _SKILL_CATEGORY_DDL),
    ("uploaded_files", _UPLOADED_FILES_DDL),
    ("distributed_locks", _DISTRIBUTED_LOCKS_DDL),
    ("api_latency_log", _API_LATENCY_LOG_DDL),
    ("session_api_tokens", """
CREATE TABLE IF NOT EXISTS session_api_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- 唯一键列用定长类型：MySQL 的 TEXT 不能直接建 UNIQUE（BLOB/TEXT column used
    -- in key specification without a key length），会话键是 task_id/conv_id，远短于 191。
    session_key VARCHAR(191) NOT NULL,
    repo_key TEXT NOT NULL DEFAULT '',
    agent_type TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT 0,
    token_sha256 TEXT NOT NULL,
    expires_at INTEGER NOT NULL DEFAULT 0,
    -- 统一会话凭据 kind=session；tko_/tk_ 由前缀 + session_key 命名空间区分。
    kind VARCHAR(16) NOT NULL DEFAULT 'session',
    -- 显式撤销标记（epoch 秒，0=未撤销）。revoke 用缩短 expires_at 表达宽限撤销，
    -- 若无此列，滑动续期会把已撤销的令牌推回 now+TTL（Issue #6562 QA O-1）。
    revoked_at INTEGER NOT NULL DEFAULT 0
)"""),
    ("event_active_guard", """
CREATE TABLE IF NOT EXISTS event_active_guard (
    repo_key    TEXT NOT NULL,
    issue_id    TEXT NOT NULL,
    agent_type  TEXT NOT NULL,
    seq         INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (repo_key, issue_id, agent_type)
)"""),
    ("grape_t_comment_dispatch_guard", """
CREATE TABLE IF NOT EXISTS grape_t_comment_dispatch_guard (
    repo_key    TEXT NOT NULL,
    agent_type  TEXT NOT NULL,
    comment_id  TEXT NOT NULL,
    event_seq   INTEGER NOT NULL DEFAULT 0,
    task_id     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (repo_key, agent_type, comment_id)
)"""),
    ("grape_t_pr_review_dedupe_guard", """
CREATE TABLE IF NOT EXISTS grape_t_pr_review_dedupe_guard (
    repo_key    TEXT NOT NULL,
    dedupe_hash VARCHAR(64) NOT NULL,
    dedupe_key  TEXT NOT NULL DEFAULT '',
    claim_token VARCHAR(64) NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (repo_key, dedupe_hash)
)"""),
    ("api_tokens", """
CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    token_sha256 TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    scopes TEXT NOT NULL DEFAULT '["public"]',
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    last_used_at TEXT DEFAULT '',
    valid_until VARCHAR(40) DEFAULT NULL
)"""),
    ("backend_agents", _BACKEND_AGENTS_DDL),
    ("knowledge_write_queue", """
CREATE TABLE IF NOT EXISTS knowledge_write_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key      TEXT NOT NULL,
    scope         TEXT NOT NULL,
    agent_type    TEXT NOT NULL DEFAULT '',
    issue_num     INTEGER DEFAULT 0,
    content       TEXT NOT NULL,
    status        TEXT DEFAULT 'accepted',
    source_seq    INTEGER DEFAULT 0,
    created_by    TEXT DEFAULT '',
    source        TEXT DEFAULT '',
    description   TEXT DEFAULT '',
    name          TEXT DEFAULT '',
    queue_status  TEXT NOT NULL DEFAULT 'pending',
    retry_count   INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT NOT NULL DEFAULT '',
    next_retry_at TEXT NOT NULL DEFAULT (datetime('now')),
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
)"""""),
    ("runtime_health_scores", """
CREATE TABLE IF NOT EXISTS runtime_health_scores (
    runtime_id          INTEGER PRIMARY KEY,          -- agent_runtimes.id
    health_score        INTEGER NOT NULL DEFAULT 100,  -- 0-100, 越高越健康
    total_tasks         INTEGER NOT NULL DEFAULT 0,    -- 近 N 天总任务数
    failed_tasks        INTEGER NOT NULL DEFAULT 0,    -- 近 N 天失败数
    completed_tasks     INTEGER NOT NULL DEFAULT 0,    -- 近 N 天完成数
    consecutive_failures INTEGER NOT NULL DEFAULT 0,   -- 连续失败次数
    failed_tasks_effective INTEGER NOT NULL DEFAULT 0,  -- Issue #498：失败衰减窗口有效失败数
    last_failure_at      VARCHAR(64) NOT NULL DEFAULT '', -- Issue #498：最近失败时间（存量库由迁移 202612150001 补列）
    zero_delivery_tasks INTEGER NOT NULL DEFAULT 0,    -- Issue #6405：零有效交付计数（独立维度，不参与健康分）
    failure_rate        REAL NOT NULL DEFAULT 0.0,     -- 失败率 (0-1)
    last_status         TEXT DEFAULT '',               -- 最近一条任务状态
    window_days         INTEGER NOT NULL DEFAULT 7,    -- 滑动窗口天数
    updated_at          TEXT DEFAULT (datetime('now'))
)"""),
    ("user_feedback", """
CREATE TABLE IF NOT EXISTS user_feedback (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT      NOT NULL DEFAULT 0,
    username        TEXT         NOT NULL DEFAULT '',
    category        TEXT         NOT NULL DEFAULT 'bug',
    title           TEXT         NOT NULL,
    description     TEXT         NOT NULL,
    page_url        TEXT         DEFAULT '',
    repo_key        TEXT         DEFAULT '',
    user_agent      TEXT         DEFAULT '',
    attachment_url  TEXT         DEFAULT '',
    attachment_name TEXT         DEFAULT '',
    status          TEXT         NOT NULL DEFAULT 'open',
    priority        INTEGER      NOT NULL DEFAULT 0,
    handler_name    TEXT         DEFAULT '',
    handler_remark  TEXT         DEFAULT '',
    handled_at      TEXT         DEFAULT NULL,
    is_deleted      INTEGER      NOT NULL DEFAULT 0,
    created_at      TEXT         DEFAULT (datetime('now')),
    updated_at      TEXT         DEFAULT (datetime('now'))
)"""),
    ("autopilot_tasks", _AUTOPILOT_TASKS_DDL),
    ("autopilot_executions", _AUTOPILOT_EXECUTIONS_DDL),
    ("grape_t_autopilot_payload_guard", _AUTOPILOT_PAYLOAD_GUARD_DDL),
    ("grape_t_event_agent_logs", _EVENT_AGENT_LOGS_DDL),
    ("grape_t_event_agent_logs_backup", _EVENT_AGENT_LOGS_BACKUP_DDL),
    ("autopilot_subscriptions", _AUTOPILOT_SUBSCRIPTIONS_DDL),
    ("grape_t_pr_issue_auto_close", _PR_ISSUE_AUTO_CLOSE_DDL),
    ("grape_t_folded_terminal", _FOLDED_TERMINAL_DDL),
    ("grape_t_task_commit_bindings", _AGENT_TASK_COMMIT_BINDINGS_DDL),
    ("grape_t_pr_failure_disposition", _PR_FAILURE_DISPOSITION_DDL),
    ("grape_t_pr_intervention_ticket", _PR_INTERVENTION_TICKET_DDL),
    # Issue #6859：逐 (repo, PR) 审查锚点表（新装库首跑建表）
    ("grape_t_pr_review_anchor", _PR_REVIEW_ANCHOR_DDL),
]

_NEW_TABLES.extend(CHANNEL_TABLE_DDL)
_NEW_TABLES.append(("grape_t_notify_pref", _NOTIFY_PREF_DDL))

_NEW_TABLES.extend([
    ("organization", _ORGANIZATION_DDL),
    ("org_member", _ORG_MEMBER_DDL),
    ("org_invitation", _ORG_INVITATION_DDL),
])

_NEW_TABLES.extend([
    ("grape_accounts", _GRAPE_ACCOUNTS_DDL),
    ("external_identities", _EXTERNAL_IDENTITIES_DDL),
    ("verification_codes", _VERIFICATION_CODES_DDL),
    ("audit_logs", _AUDIT_LOGS_DDL),
    ("signup_whitelist", _SIGNUP_WHITELIST_DDL),
    ("login_failures", _LOGIN_FAILURES_DDL),
    ("grape_t_credential_reveal_log", _CREDENTIAL_REVEAL_LOG_DDL),
    ("exchange_codes", _EXCHANGE_CODES_DDL),
    ("binding_tickets", _BINDING_TICKETS_DDL),
])
_NEW_TABLES.extend([
    ("grape_t_beta_apply_email", _BETA_APPLY_EMAIL_DDL),
])

_NEW_TABLES.extend([
    ("grape_t_install_hosts", _INSTALL_HOSTS_DDL),
    ("grape_t_install_records", _INSTALL_RECORDS_DDL),
    ("grape_t_install_records_host_status_idx", _INSTALL_RECORDS_IDX_DDL),
    ("grape_t_install_records_status_idx", _INSTALL_RECORDS_STATUS_IDX_DDL),
])


_NEW_TABLES.extend([
    ("community_posts", _COMMUNITY_DDL),
    ("community_comments", _COMMUNITY_COMMENTS_DDL),
    ("community_post_likes", _COMMUNITY_LIKES_DDL),
])

_NEW_TABLES.extend([
    ("obs_llm_usage", _OBS_LLM_USAGE_DDL),
    ("obs_llm_usage_archive", _OBS_LLM_USAGE_ARCHIVE_DDL),
])


_NEW_TABLES.extend([
    ("obs_alert_rules", _OBS_ALERT_DDL),
    ("obs_alert_events", _OBS_ALERT_EVENTS_DDL),
])

_NEW_TABLES.extend([
    ("obs_runtime_samples", _OBS_RUNTIME_SAMPLES_DDL),
    ("obs_metric_rollup", _OBS_METRIC_ROLLUP_DDL),
])

_NEW_TABLES.extend([
    ("obs_slo", _OBS_SLO_DDL),
    ("obs_slo_snapshots", _OBS_SLO_SNAPSHOTS_DDL),
])

_NEW_TABLES.extend([
    ("obs_log", _OBS_LOG_DDL),
    ("grape_t_obs_dashboard_layouts", _OBS_DASHBOARD_LAYOUTS_DDL),
    ("grape_t_obs_log_signatures", _OBS_LOG_SIGNATURES_DDL),
    ("grape_t_obs_repo_pipeline_snapshot", OBS_REPO_PIPELINE_SNAPSHOT_DDL),
])

_NEW_TABLES.extend([
    ("grape_t_obs_webhook_rejects", _OBS_WEBHOOK_REJECTS_DDL),
])

_NEW_TABLES.extend([
    ("grape_t_obs_runtime_credential_rejects", _OBS_RUNTIME_CREDENTIAL_REJECTS_DDL),
])

_NEW_TABLES.extend([
    ("grape_t_obs_broker_ctrl", _OBS_BROKER_CTRL_DDL),
])

_NEW_TABLES.extend([
    ("grape_t_obs_runtime_credential_tombstones", _OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL),
])

_NEW_TABLES.extend(OBS_TRACK_DDL_LIST)

from src.domains.mgmt.schema_ddl import _CONTEXT_DDL, _CONTEXT_INDEXES  # noqa: E402
_CONTEXT_TABLE_NAMES = (
    "t_context_scope", "t_context_version", "t_context_manifest_artifact", "t_context_content",
    "t_context_search_term", "t_context_search_doc",
    "t_context_manifest_claim", "t_context_manifest_citation", "t_context_manifest_edge",
    "t_context_idem",
    "t_context_approval", "t_context_redaction", "t_context_audit", "t_context_access",
    "t_context_staged",
    "t_context_source_hash", "t_context_job", "t_context_delivery",
)
_NEW_TABLES.extend(zip(_CONTEXT_TABLE_NAMES, _CONTEXT_DDL))
_NEW_TABLES.extend(
    (sql.split("INDEX IF NOT EXISTS ", 1)[1].split()[0], sql) for sql in _CONTEXT_INDEXES
)

_NEW_TABLES.extend([
    ("grape_t_obs_incident_windows", _OBS_INCIDENT_WINDOWS_DDL),
    ("grape_t_obs_incident_issues", _OBS_INCIDENT_ISSUES_DDL),
])

_ORG_ID_TABLES = [
    "managed_repos",
    "runtime_credentials",
    "agent_runtimes",
    "skill",
    "devops_pipeline_scene",
    "scene_market",
    "agent_shared_knowledge",
    "events",
    "agent_tasks",
    "devops_agent_session",
    "chat_conversations",
    "issue",
    "session_api_tokens",
]


def _migrate_add_org_id_columns():
    try:
        with db_lock:
            c = db.cursor()
            for table in _ORG_ID_TABLES:
                _ensure_column(c, table, "org_id", "TEXT DEFAULT ''")
            db.commit()
            log.info("org_id columns ensured on all core tables")
    except Exception as e:
        log.warning(f"org_id column migration failed: {e}")


_CONFIG_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "configs")

_SEED_FILES = [
    ("agent_type", "agent-description.json", "agent_type"),
]


_INDEX_CREATE_FAILURES: dict[str, tuple[str, str]] = {}


def _index_name(ddl: str) -> str:
    m = re.search(
        r"(?i)\bINDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\[]?(\w+)", str(ddl or ""))
    return m.group(1) if m else ""


def _index_table_physical(table: str) -> str:
    if not table:
        return ""
    try:
        from src.kernel import db as _kdb
        if not _kdb.schema_mode_enabled():
            return table
        if "." in table:
            return table
        schema = _kdb.TABLE_REGISTRY.get(table)
        if schema:
            return _kdb.table(schema, table)
        return table
    except Exception:
        return table


def _split_relation(relation: str) -> tuple[str, str]:
    if "." in relation:
        schema, _, name = relation.partition(".")
        return schema, name
    return "", relation


def _relation_index_present(c, relation: str, index_name: str) -> bool:
    schema, name = _split_relation(relation)
    if _mysql_backend() and schema:
        row = c.execute(
            "SELECT 1 FROM information_schema.statistics "
            "WHERE TABLE_SCHEMA=? AND TABLE_NAME=? AND INDEX_NAME=? LIMIT 1",
            (schema, name, index_name)).fetchone()
        return bool(row)
    return _index_present(c, name, index_name)


def _relation_base_table_present(c, relation: str) -> bool:
    schema, name = _split_relation(relation)
    if _mysql_backend() and schema:
        return bool(c.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE TABLE_SCHEMA=? AND TABLE_NAME=? AND TABLE_TYPE='BASE TABLE'",
            (schema, name)).fetchone()[0])
    return _base_table_present(c, name)


def _record_index_failure(ddl: str, err: Exception) -> None:
    table = _index_table_physical(_index_table(ddl))
    name = _index_name(ddl) or str(ddl or "").strip()[:60]
    key = f"{table}.{name}" if table else name
    _INDEX_CREATE_FAILURES[key] = (str(ddl or ""), str(err or ""))


def index_create_failures() -> list[str]:
    return sorted(_INDEX_CREATE_FAILURES)


def _finalize_index_failures() -> None:
    if not _INDEX_CREATE_FAILURES:
        return
    try:
        with db_lock:
            c = db.cursor()
            for key, (ddl, _err) in list(_INDEX_CREATE_FAILURES.items()):
                relation = _index_table_physical(_index_table(ddl))
                index_name = _index_name(ddl)
                if _relation_index_present(c, relation, index_name) or (
                        relation and not _relation_base_table_present(c, relation)):
                    _INDEX_CREATE_FAILURES.pop(key, None)
    except Exception as e:
        log.warning(f"index failure finalize skipped: {e}")


def _create_tables():
    _INDEX_CREATE_FAILURES.clear()
    for name, ddl in _NEW_TABLES:
        if _owned_skip(name, "create table"):
            continue
        try:
            with db_lock:
                db.execute(ddl)
                db.commit()
            log.info(f"Table '{name}' ready")
        except Exception as e:
            log.warning(f"Create table '{name}' failed: {e}")

    try:
        from src.domains.runtime.im.engine_wiring import ensure_channel_schema, ensure_notify_outbox_schema
        from src.kernel.table_ownership import db_name_domain
        _dom = db_name_domain()
        with db_lock:
            if _dom in (None, "mgmt"):
                ensure_channel_schema(db)
                ensure_notify_outbox_schema(db)
            db.commit()
        if _dom in (None, "mgmt"):
            log.info("IM channel tables ready "
                     "(grape_t_channel_installation / session_binding / inbound_dedup / sender_identity)")
        else:
            log.info(f"IM channel tables owned by mgmt, skipped in domain={_dom}")
    except Exception as e:
        log.warning(f"IM channel tables setup failed: {e}")
    try:
        from src.domains.runtime.im.engine_wiring import ensure_notify_outbox_schema
        with db_lock:
            ensure_notify_outbox_schema(db)
            db.commit()
        log.info("IM notify outbox columns ready (grape_t_channel_outbound_card)")
    except Exception as e:
        log.warning(f"IM notify outbox setup failed: {e}")

    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "verification_codes", "ip", "VARCHAR(64) DEFAULT ''")
            db.commit()
    except Exception as e:
        log.warning(f"Ensure verification_codes.ip column failed: {e}")

    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "plugin", "org_id", "INTEGER DEFAULT 0")
            _ensure_column(c, "grape_accounts", "last_login_at", "TEXT DEFAULT NULL")
            _ensure_column(c, "grape_accounts", "email_verified", "INTEGER DEFAULT 0")
            _ensure_column(c, "grape_accounts", "email_source", "VARCHAR(16) DEFAULT NULL")
            _ensure_column(c, "grape_accounts", "email_is_placeholder", "INTEGER DEFAULT 0")
            _ensure_column(c, "grape_accounts", "created_by_oauth", "INTEGER DEFAULT 0")
            db.commit()
    except Exception as e:
        log.warning(f"Ensure grape_accounts columns failed: {e}")

    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "external_identities", "status", "INTEGER DEFAULT 1")
            _ensure_column(c, "external_identities", "unbound_at", "TEXT DEFAULT NULL")
            _ensure_column(c, "external_identities", "token_expires_at", "TEXT DEFAULT ''")
            db.commit()
    except Exception as e:
        log.warning(f"Ensure external_identities columns failed: {e}")

    try:
        from src.kernel.mysql_compat import get_db_backend
        if get_db_backend() == "mysql":
            with db_lock:
                c = db.cursor()
                _ok = _destructive_ddl(
                    c, mgmt_mig.ALTER_GRAPE_ACCOUNTS,
                    kind_hint="cleanup")
                db.commit()
                if _ok:
                    log.info("grape_accounts.email Default corrected to NULL")
    except Exception as e:
        log.warning(f"Fix email Default failed (may be SQLite, expected): {e}")

    _index_sqls = [
        "CREATE INDEX IF NOT EXISTS idx_vc_email_scene "
        "ON verification_codes(email, scene, used, expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_vc_ip_time "
        "ON verification_codes(ip, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_lf_identifier_time "
        "ON login_failures(identifier, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_lf_ip_time "
        "ON login_failures(ip, created_at)",

        "CREATE INDEX IF NOT EXISTS idx_crl_user_time "
        "ON grape_t_credential_reveal_log(user_id, created_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_seq "
        "ON audit_logs(seq)",
        "CREATE INDEX IF NOT EXISTS idx_obs_llm_task ON obs_llm_usage(task_id)",
        "CREATE INDEX IF NOT EXISTS idx_obs_llm_time ON obs_llm_usage(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_obs_llm_model ON obs_llm_usage(model_key, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_obs_llm_repo ON obs_llm_usage(repo_key, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_obs_llm_run ON obs_llm_usage(run_kind, run_id)",
        "CREATE INDEX IF NOT EXISTS idx_obs_llm_arc_time ON obs_llm_usage_archive(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_obs_llm_arc_task ON obs_llm_usage_archive(task_id)",
        "CREATE INDEX IF NOT EXISTS idx_obs_alert_open ON obs_alert_events(rule_id, dim_key, status)",
        "CREATE INDEX IF NOT EXISTS idx_obs_alert_repo ON obs_alert_events(repo_key, last_seen_at)",
        "CREATE INDEX IF NOT EXISTS idx_obs_alert_status ON obs_alert_events(status, last_seen_at)",
        "CREATE INDEX IF NOT EXISTS idx_obs_sample_rt ON obs_runtime_samples(runtime_id, sampled_at)",
        "CREATE INDEX IF NOT EXISTS idx_obs_sample_time ON obs_runtime_samples(sampled_at)",
        "CREATE INDEX IF NOT EXISTS idx_webhook_inbox_claim "
        "ON grape_t_webhook_inbox(status, next_attempt_at, lease_expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_obs_slo_enabled ON obs_slo(enabled, scope_type)",
        "CREATE INDEX IF NOT EXISTS idx_obs_slo_snap ON obs_slo_snapshots(slo_id, bucket_start)",
        "CREATE INDEX IF NOT EXISTS idx_obs_rollup_metric ON obs_metric_rollup(metric, resolution, bucket_start)",
        "CREATE INDEX IF NOT EXISTS idx_obs_rollup_repo ON obs_metric_rollup(repo_key, bucket_start)",
        "CREATE INDEX IF NOT EXISTS idx_obs_log_ts ON obs_log(ts)",
        "CREATE INDEX IF NOT EXISTS idx_obs_log_level_ts ON obs_log(level, ts)",
        "CREATE INDEX IF NOT EXISTS idx_obs_log_task ON obs_log(task_id)",
        "CREATE INDEX IF NOT EXISTS idx_obs_log_repo_ts ON obs_log(repo_key, ts)",
    ]

    for idx_sql in _index_sqls:
        try:
            with db_lock:
                db.execute(idx_sql)
                db.commit()
        except Exception as e:
            _record_index_failure(idx_sql, e)
            log.warning(f"Create index failed: {e}")

    if not _owned_skip("grape_accounts", "ensure active email index"):
        try:
            with db_lock:
                c = db.cursor()
                _stats = ensure_active_email_index(c)
                db.commit()
            log.info(f"grape_accounts uq_active_email ready: {_stats}")
        except Exception as e:
            log.error(f"grape_accounts uq_active_email 建立/复查失败（新装库口径）: {e}")
            raise


def _mysql_backend() -> bool:
    try:
        from src.kernel.mysql_compat import get_db_backend
        return get_db_backend() == "mysql"
    except Exception:
        return False


_DDL_MANUAL_REVIEW: List[str] = []

_LEGACY_BLOCKED_DDL: List[str] = []


_strip_null_default = _ddl_safety.strip_null_default
_strip_text_default = _ddl_safety.strip_text_default
_NonOwnerObject = _ddl_safety.NonOwnerObject


def _base_table_present(c, tbl: str) -> bool:
    try:
        if _mysql_backend():
            return bool(c.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND TABLE_TYPE='BASE TABLE'",
                (tbl,)).fetchone()[0])
        return bool(c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone())
    except Exception:
        return True


def _is_base_table(c, tbl: str) -> bool:
    if not _mysql_backend():
        return True
    try:
        row = c.execute(
            "SELECT table_type FROM information_schema.tables "
            "WHERE table_schema=DATABASE() AND table_name=?",
            (tbl,),
        ).fetchone()
        if not row:
            return True
        return str(row[0]).upper() == "BASE TABLE"
    except Exception:
        return True


def _owned_skip(table: str, what: str = "") -> bool:
    try:
        from src.kernel import table_ownership as _own
        owner = _own.foreign_owner(table)
        if owner:
            log.info(f"[DDL_SKIP] {what} `{table}`: owner={owner} current={_own.current_domain()}")
            return True
    except Exception as exc:
        log.warning(f"[DDL_SKIP] ownership guard error on `{table}`: {exc}")
    return False


def _migration_conn(domain: str, default=None):
    try:
        from src.kernel import db_registry
        if db_registry.lib_enabled() and db_registry.uses_own_dsn(domain) \
                and db_registry.current_domain() != domain:
            conn, _qualifier = db_registry.connection_for(domain)
            if conn is not None:
                return conn
    except Exception as e:
        log.warning(f"_migration_conn({domain}) 不可用，回落进程库: {e}")
    return default if default is not None else db


def _index_table(ddl: str) -> str:
    try:
        low = ddl.lower()
        i = low.find(" on ")
        if i < 0:
            return ""
        name = ddl[i + 4:].strip().split("(")[0].strip().strip('`"')
        return name.split()[0] if name else ""
    except Exception:
        return ""


def _ensure_column(c, tbl: str, col: str, ddl: str, allow_copy: bool = False,
                   strict: bool = False, force: bool = False,
                   raise_on_guard: bool = False):
    result = _ddl_safety.ensure_column(
        c, tbl, col, ddl,
        allow_copy=allow_copy, strict=strict, force=force,
        raise_on_guard=raise_on_guard,
        guard=_owned_skip,
        is_base_table=_is_base_table,
        mysql_backend=_mysql_backend,
        manual_review=_DDL_MANUAL_REVIEW,
        blocked_ddl=_LEGACY_BLOCKED_DDL,
        non_owner_exc=_NonOwnerObject,
        mdl_exc=_MdlWaitTimeout,
        is_mdl_timeout_fn=_is_mdl_timeout,
    )
    try:
        from src.domains.runtime.schema_probe import (
            bump_schema_epoch, invalidate_schema_cache)
        _reason = f"db_setup._ensure_column:{tbl}.{col}"
        bump_schema_epoch(c, _reason)
        invalidate_schema_cache(_reason)
    except Exception as _e:
        log.warning(f"schema cache invalidation failed after _ensure_column({tbl}.{col}): {_e}")
    return result


def _rename_column_if_exists(c, tbl: str, old: str, new: str):
    cols = [r[1] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()]
    if old not in cols:
        return
    if new not in cols:
        _destructive_ddl(c, f"ALTER TABLE {tbl} RENAME COLUMN {old} TO {new}",
                         kind_hint="cleanup")
        return
    try:
        otype = [r[2] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall() if r[1] == old][0].upper()
    except Exception:
        otype = "TEXT"
    if "INT" in otype:
        c.execute(f"UPDATE {tbl} SET {new}=CASE WHEN {new} IS NULL OR {new}=0 THEN {old} ELSE {new} END WHERE {old} IS NOT NULL AND {old}!=0")
    else:
        c.execute(f"UPDATE {tbl} SET {new}=CASE WHEN {new} IS NULL OR {new}='' THEN {old} ELSE {new} END WHERE {old} IS NOT NULL AND {old}!=''")
    _destructive_ddl(c, f"ALTER TABLE {tbl} DROP COLUMN {old}", kind_hint="cleanup")


def _copy_backend_to_runtime(c):
    cols = [r[1] for r in c.execute("PRAGMA table_info(backend_agents)").fetchall()]
    if "name" not in cols:
        return
    rcols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
    rows = c.execute("SELECT id, name, display_name, installed, cli_path, version, healthy, pip_package, scope, owner_id, updated_at FROM backend_agents").fetchall()
    for r in rows:
        rid, name, display, installed, cli, ver, healthy, pip, scope, owner, updated = r
        existing = c.execute(runtime_mig.SELECT_AGENT_RUNTIMES,
                             (name.lower() if name else name, scope or "global", owner or "")).fetchone()
        if existing:
            c.execute(runtime_mig.UPDATE_AGENT_RUNTIMES,
                      (display or name, 1 if installed else 0, cli or "", ver or "", 1 if healthy else 0, pip or "", updated or "", existing[0]))
        else:
            c.execute(runtime_mig.INSERT_IGNORE_AGENT_RUNTIMES,
                      (rid, name, display or name, 1 if installed else 0, cli or "", ver or "", 1 if healthy else 0, pip or "", scope or "global", owner or "", updated or ""))


def _create_indexes():
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_events_repo_key ON events(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_events_issue_id ON events(issue_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_status ON events(status)",
        "CREATE INDEX IF NOT EXISTS idx_events_repo_issue ON events(repo_key, issue_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_repo_issue_agent_status "
        "ON events(repo_key, issue_id, agent_type, status)",
        "CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_agent_sessions_repo ON devops_agent_session(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_event_route_config_repo ON event_route_config(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_bot_seen_messages_app_id ON bot_seen_messages(app_id)",
        "CREATE INDEX IF NOT EXISTS idx_bot_seen_messages_seen_at ON bot_seen_messages(seen_at)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_user_status ON tasks(user_id, status)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_repo_issue ON issue(repo_key, issue_number)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_runtime ON agent_tasks(runtime_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_runtime_status ON agent_tasks(runtime_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_session ON agent_tasks(agent_session_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_event ON agent_tasks(event_seq)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_issue_session ON agent_tasks(issue_session_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_repo_status ON agent_tasks(repo_key, status)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runtimes_engine_uid ON agent_runtimes(engine_uid)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_runtime_credentials_credential_uid ON runtime_credentials(credential_uid)",
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_engine_uid ON agent_tasks(engine_uid)",
        "CREATE INDEX IF NOT EXISTS idx_agent_type_runtime_pool_engine_uid ON agent_type_runtime_pool(engine_uid)",
        "CREATE INDEX IF NOT EXISTS idx_engine_capabilities_engine_uid ON engine_capabilities(engine_uid)",
        "CREATE INDEX IF NOT EXISTS idx_task_messages_engine_uid ON task_messages(engine_uid)",
        "CREATE INDEX IF NOT EXISTS idx_issue_agent_session_repo ON issue_agent_session(repo_key, agent_type, issue_id)",
        "CREATE INDEX IF NOT EXISTS idx_task_messages_task ON task_messages(task_id)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_category_id ON scene_market(category_id)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_is_featured ON scene_market(is_featured)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_source ON scene_market(source)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_scope ON scene_market(scope)",
        "CREATE INDEX IF NOT EXISTS idx_scene_market_repo_key ON scene_market(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_uploaded_files_scope ON uploaded_files(scope, is_active, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_uploaded_files_ref ON uploaded_files(ref_table, ref_id, is_active)",
        "CREATE INDEX IF NOT EXISTS idx_scene_skill_ref_skill_name ON scene_skill_ref(skill_name)",
        "CREATE INDEX IF NOT EXISTS idx_skill_is_featured ON skill(is_featured)",
        "CREATE INDEX IF NOT EXISTS idx_skill_category_id ON skill(category_id)",
        "CREATE INDEX IF NOT EXISTS idx_market_scene_id ON devops_pipeline_scene(market_scene_id)",
        "CREATE INDEX IF NOT EXISTS idx_latency_log_created ON api_latency_log(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_latency_log_path ON api_latency_log(path)",
        "CREATE INDEX IF NOT EXISTS idx_latency_log_duration ON api_latency_log(duration_ms)",
        "CREATE INDEX IF NOT EXISTS idx_latency_log_source ON api_latency_log(source)",

        "CREATE INDEX IF NOT EXISTS idx_kwq_status_retry ON knowledge_write_queue(queue_status, next_retry_at)",
        "CREATE INDEX IF NOT EXISTS idx_kwq_dim_created ON knowledge_write_queue(repo_key, scope, agent_type, issue_num, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_kwq_source_seq ON knowledge_write_queue(repo_key, source_seq)",
        "CREATE INDEX IF NOT EXISTS idx_autopilot_tasks_enabled ON autopilot_tasks(enabled)",
        "CREATE INDEX IF NOT EXISTS idx_autopilot_tasks_repo ON autopilot_tasks(repo_key)",
        "CREATE INDEX IF NOT EXISTS idx_autopilot_exec_task ON autopilot_executions(task_id)",
        "CREATE INDEX IF NOT EXISTS idx_autopilot_exec_status ON autopilot_executions(status)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_conv_repo_issue "
        "ON chat_conversations (user_id, repo_key, issue_number, conv_type) "
        "WHERE issue_number > 0 AND repo_key != '' AND conv_type = 'task'",
        "CREATE INDEX IF NOT EXISTS idx_chat_conv_status ON chat_conversations(status)",
    ]
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "autopilot_tasks", "created_by", "TEXT DEFAULT ''")
            from src.kernel.session_manager import _is_mysql_backend
            if _is_mysql_backend():
                _destructive_ddl(c, "ALTER TABLE autopilot_tasks MODIFY COLUMN created_by TEXT", kind_hint="cleanup")
            db.commit()
    except Exception as e:
        log.error(f"autopilot_tasks created_by migration failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _dup_groups = c.execute(
                runtime_mig.SELECT_ISSUE).fetchall()
            _del = 0
            for _rk, _num in _dup_groups:
                _rows = c.execute(
                    runtime_mig.SELECT_ISSUE__CREATE_INDEXES,
                    (_rk, _num)).fetchall()
                if len(_rows) < 2:
                    continue
                def _pri(_st):
                    return {"processing": 5, "awaiting_input": 4, "active": 4, "pending_review": 3,
                            "failed": 3, "completed": 2, "cancelled": 1}.get(_st or "", 0)
                _keep = max(_rows, key=lambda r: (_pri(r[1]), r[2] or "", r[0]))
                for _r in _rows:
                    if _r[0] != _keep[0]:
                        c.execute(runtime_mig.DELETE_ISSUE, (_r[0],))
                        _del += 1
            if _del:
                db.commit()
                log.info(f"issue dedupe: removed {_del} duplicate row(s) before unique index")
    except Exception as e:
        log.warning(f"issue dedupe cleanup failed: {e}")

    try:
        with db_lock:
            c = db.cursor()
            for _r in c.execute("PRAGMA index_list('issue')").fetchall():
                if _r[1] == "idx_tasks_repo_issue" and not _r[2]:
                    from src.kernel.session_manager import _is_mysql_backend as _imb
                    if _imb():
                        c.execute("DROP INDEX idx_tasks_repo_issue ON issue")
                    else:
                        c.execute("DROP INDEX idx_tasks_repo_issue")
                    db.commit()
                    log.info("Dropped non-unique idx_tasks_repo_issue for unique re-create")
                    break
    except Exception as e:
        log.warning(f"ensure unique idx_tasks_repo_issue prep failed: {e}")

    for idx in indexes:
        _idx_tbl = _index_table(idx)
        if _idx_tbl and _owned_skip(_idx_tbl, "create index"):
            continue
        try:
            with db_lock:
                db.execute(idx)
                db.commit()
        except Exception as e:
            _record_index_failure(idx, e)
            log.warning(f"Create index failed: {e}")

    try:
        with db_lock:
            c = db.cursor()
            _need_upgrade = False
            try:
                c.execute("SELECT NON_UNIQUE FROM information_schema.statistics "
                          "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='issue' AND INDEX_NAME='idx_tasks_repo_issue' LIMIT 1")
                row = c.fetchone()
                _need_upgrade = bool(row and row[0] == 1)
            except Exception:
                pass
            if _need_upgrade:
                from src.kernel.session_manager import _is_mysql_backend as _imb
                if _imb():
                    c.execute("DROP INDEX idx_tasks_repo_issue ON issue")
                else:
                    c.execute("DROP INDEX idx_tasks_repo_issue")
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_repo_issue ON issue(repo_key, issue_number)")
                db.commit()
                log.info("Upgraded idx_tasks_repo_issue to UNIQUE")
    except Exception as e:
        log.warning(f"Upgrade idx_tasks_repo_issue to UNIQUE failed: {e}")


def _seed_owners_missing() -> list[str]:
    try:
        from src.kernel import table_ownership as _own
        mapping = _own.owner_map() or {}
    except Exception as exc:
        log.warning(f"seed 归属自检跳过（归属清单不可用：{exc}）")
        return []

    missing: list[str] = []
    for seed_key, json_file, table in _SEED_FILES:
        if not (mapping.get(table) or "").strip():
            missing.append(table)
            log.error(
                f"[SEED_OWNERSHIP] 种子表 `{table}` 在 table_ownership.json 无归属"
                f"（seed_key={seed_key}, file={json_file}）→ 三库模式下无人导入"
            )
    return missing


def _seed_from_json():
    _seed_owners_missing()
    seed_files = [(k, j, t) for (k, j, t) in _SEED_FILES if not _owned_skip(t, "seed")]
    if not seed_files:
        log.info("seed: 无本域归属的种子表，跳过（三库模式由 owner 域进程负责）")
        return

    with db_lock:
        c = db.cursor()
        c.execute(runtime_mig.SELECT_META)
        row = c.fetchone()
        seeded_keys = set(row[0].split(",")) if row and row[0] else set()

    for seed_key, json_file, db_table in seed_files:
        if seed_key in seeded_keys:
            log.info(f"Seed key '{seed_key}' already run, skip")
            continue

        filepath = os.path.join(_CONFIG_DIR, json_file)
        if not os.path.exists(filepath):
            log.warning(f"Seed file not found: {filepath}")
            continue

        with db_lock:
            c = db.cursor()
            c.execute(f"SELECT COUNT(*) FROM {db_table}")
            count = c.fetchone()[0]
            if count > 0 and db_table != "agent_type":
                continue

        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)

        _insert_seed_data(seed_key, data)

        with db_lock:
            c = db.cursor()
            seeded_keys.add(seed_key)
            c.execute(runtime_mig.UPSERT_META__SEED_FROM_JSON,
                      (",".join(sorted(seeded_keys)),))
            db.commit()
        log.info(f"Seeded {db_table} from {json_file}")


_EVENT_ACTION_FILTER_DEFAULTS = (
        ("issue_updated", "update", 1, "user", '["description","title"]', '["assignees","labels"]', ""),
        ("issue_updated", "close", 2, "any", "", "", "close_issue_tasks"),
        ("issue_updated", "reopen", 0, "any", "", "", ""),
        ("pull_request_opened", "open",   1, "any", "", "", ""),
        ("pull_request_opened", "update", 1, "user", "", "", ""),
        ("pull_request_opened", "close",  0, "any", "", "", ""),
        ("pull_request_opened", "reopen", 0, "any", "", "", ""),
        ("pull_request_opened", "merge",  1, "any", "", "", ""),
        ("pull_request_merged", "merge",  1, "any", "", "", ""),
        ("pull_request_updated", "open",   1, "any", "", "", ""),
        ("pull_request_updated", "update", 1, "user", "", "", ""),
        ("pull_request_updated", "close",  0, "any", "", "", ""),
        ("pull_request_updated", "reopen", 0, "any", "", "", ""),
        ("pull_request_review", "review",  0, "any", "", "", ""),
        ("pull_request_review", "approve", 0, "any", "", "", ""),
        ("pull_request_closed", "close",   0, "any", "", "", ""),
)

_EVENT_ACTION_FILTER_DEFAULT_KEYS = tuple((evt, act) for evt, act, *_ in _EVENT_ACTION_FILTER_DEFAULTS)


def _seed_event_action_filter():
    with db_lock:
        c = db.cursor()
        for evt, act, allow, actor, req_changes, block_changes, side_effect in _EVENT_ACTION_FILTER_DEFAULTS:
            try:
                c.execute(
                    mgmt_mig.INSERT_IGNORE_EVENT_ACTION_FILTER,
                    (evt, act, allow, actor, req_changes, block_changes, side_effect))
            except Exception as e:
                log.warning(f"event_action_filter seed failed ({evt}:{act}): {e}")
        db.commit()


def _fn_seed_agent_types_from_config() -> None:
    filepath = os.path.join(_CONFIG_DIR, "agent-description.json")
    if not os.path.exists(filepath):
        log.warning(f"seed-agent-types: {filepath} not found, skip "
                    f"(container image needs .dockerignore to whitelist configs seeds)")
        return
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log.warning(f"seed-agent-types: failed to read {filepath}: {e}")
        return
    if not isinstance(data, dict) or not data:
        log.warning(f"seed-agent-types: {filepath} empty or not a dict, skip")
        return

    inserted = 0
    conn = _migration_conn("runtime")
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        for agent_type, info in data.items():
            info = info or {}
            agent_type = role_to_legacy(agent_type)
            c.execute(
                runtime_mig.INSERT_IGNORE_AGENT_TYPE,
                (
                    agent_type,
                    info.get("name", agent_type),
                    info.get("description", ""),
                    info.get("icon", ""),
                    info.get("order_num", 0),
                    json.dumps(info.get("subscribe_events", []), ensure_ascii=False),
                    1 if info.get("enable", True) else 0,
                ),
            )
            inserted += c.rowcount if c.rowcount and c.rowcount > 0 else 0
        conn.commit()
        if inserted > 0:
            c.execute(runtime_mig.SELECT_META__FN_SEED_AGENT_TYPES_FROM_CON)
            row = c.fetchone()
            seeded = set(row[0].split(",")) if row and row[0] else set()
            if "agent_type" not in seeded:
                seeded.add("agent_type")
                c.execute(
                    runtime_mig.UPSERT_META__FN_SEED_AGENT_TYPES_FROM_CON,
                    (",".join(sorted(seeded)),),
                )
                conn.commit()
    log.info(f"seed-agent-types: upserted {inserted} agent type(s) from agent-description.json")


def _fn_seed_event_action_filter_once() -> None:
    with db_lock:
        c = db.cursor()
        c.execute(mgmt_mig.SELECT_EVENT_ACTION_FILTER_KEYS__FN_SEED_EVENT_ACTION_FILTER_ONCE)
        before = {(row[0], row[1]) for row in c.fetchall()}
    missing = [k for k in _EVENT_ACTION_FILTER_DEFAULT_KEYS if k not in before]
    if not missing:
        log.info(f"seed-event-action-filter: all {len(_EVENT_ACTION_FILTER_DEFAULT_KEYS)} "
                 f"default rule(s) present, skip")
        return
    _seed_event_action_filter()
    with db_lock:
        c = db.cursor()
        c.execute(mgmt_mig.SELECT_EVENT_ACTION_FILTER_KEYS__FN_SEED_EVENT_ACTION_FILTER_ONCE)
        after = {(row[0], row[1]) for row in c.fetchall()}
    still_missing = [k for k in missing if k not in after]
    if still_missing:
        raise RuntimeError(
            f"seed-event-action-filter: 补种后仍缺 {still_missing}，缺失规则会按放行处理 → 迁移不盖章下次重试")
    log.info(f"seed-event-action-filter: backfilled {len(missing)} missing default rule(s): {missing}")


def _fn_backfill_event_action_filter_defaults() -> None:
    _fn_seed_event_action_filter_once()


def _postcheck_backfill_event_action_filter_defaults() -> None:
    with db_lock:
        c = db.cursor()
        c.execute(mgmt_mig.SELECT_EVENT_ACTION_FILTER_KEYS__FN_SEED_EVENT_ACTION_FILTER_ONCE)
        have = {(row[0], row[1]) for row in c.fetchall()}
    missing = [k for k in _EVENT_ACTION_FILTER_DEFAULT_KEYS if k not in have]
    if missing:
        raise RuntimeError(f"event_action_filter 默认规则仍缺 {missing}（缺项会命中 no_rule 放行）")


def _insert_seed_data(table: str, data: dict):
    with db_lock:
        c = db.cursor()
        if table == "event_route_config":
            for event_type, skill in data.get("routing", {}).items():
                c.execute(
                    mgmt_mig.INSERT_IGNORE_EVENT_ROUTE_CONFIG,
                    ("", event_type, skill)
                )
            for repo_key, routes in data.get("repo_routing", {}).items():
                for event_type, skill in routes.items():
                    c.execute(
                        mgmt_mig.INSERT_IGNORE_EVENT_ROUTE_CONFIG__INSERT_SEED_DATA,
                        (repo_key, event_type, skill)
                    )

        elif table == "agent_type":
            for agent_type, info in data.items():
                agent_type = role_to_legacy(agent_type)
                display_name = info.get("name", agent_type)
                description = info.get("description", "")
                icon = info.get("icon", "")
                order_num = info.get("order_num", 0)
                subscribe_events = json.dumps(info.get("subscribe_events", []), ensure_ascii=False)
                enable = 1 if info.get("enable", True) else 0
                c.execute(
                    runtime_mig.UPSERT_AGENT_TYPE,
                    (agent_type, display_name, description, icon, order_num, subscribe_events, enable)
                )

        elif table == "agent_registry":
            pass

        db.commit()


def _migrate_whitelist_from_file():
    try:
        from src.kernel.config import LOGIN_WHITELIST_PATH
        if not os.path.exists(LOGIN_WHITELIST_PATH):
            return
        with db_lock:
            c = db.cursor()
            count = c.execute(mgmt_mig.SELECT_LOGIN_WHITELIST).fetchone()[0]
            if count > 0:
                return
        with open(LOGIN_WHITELIST_PATH, encoding="utf-8") as f:
            data = json.load(f)
        wl = data.get("whitelist") if isinstance(data, dict) else None
        if not wl:
            return
        imported = 0
        with db_lock:
            for username in wl:
                try:
                    c.execute(mgmt_mig.INSERT_IGNORE_LOGIN_WHITELIST,
                              ("gitcode", username, "from file"))
                    imported += c.rowcount
                except Exception:
                    pass
            db.commit()
        if imported:
            log.info(f"Whitelist migrated from file: {imported} users")
    except Exception as e:
        log.warning(f"Whitelist file migration skipped: {e}")


def _fn_login_whitelist_row_columns() -> None:
    with db_lock:
        c = db.cursor()
        if _mysql_backend():
            _row = c.execute(
                "SELECT TABLE_TYPE FROM information_schema.tables "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='login_whitelist'").fetchone()
            if _row and str(_row[0]).upper() == "VIEW":
                log.info("login_whitelist 在本库为跨库视图，补列归属 owner 基表，跳过 ALTER")
                return
        _ensure_column(c, "login_whitelist", "provider", "VARCHAR(32) DEFAULT NULL", strict=True)
        _ensure_column(c, "login_whitelist", "username", "VARCHAR(128) DEFAULT ''", strict=True)
        if _mysql_backend():
            c.execute(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='login_whitelist' "
                "AND COLUMN_NAME='username_lower'")
            if c.fetchone()[0] == 0:
                c.execute(
                    mgmt_mig.ALTER_LOGIN_WHITELIST)
            c.execute(
                "SELECT COUNT(*) FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='login_whitelist' "
                "AND INDEX_NAME='uq_login_whitelist_row'")
            if c.fetchone()[0] == 0:
                c.execute(
                    mgmt_mig.ALTER_LOGIN_WHITELIST__FN_LOGIN_WHITELIST_ROW_COLUM)
        else:
            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_login_whitelist_row "
                "ON login_whitelist(provider, LOWER(username)) "
                "WHERE provider IS NOT NULL AND username != ''")
        db.commit()


def _init_scene_category_data():
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        if get_meta_value("scene_category_seeded") == "1":
            return
        categories = [
            ("通用", "general", "⚙", 1),
            ("移动开发", "mobile", "🍃", 2),
            ("云原生", "cloud-native", "☁", 3),
            ("IaC", "iac", "🏗️", 4),
            ("技能开发", "skill-dev", "🔧", 5),
            ("AI应用", "ai", "🤖", 6),
            ("内容创作", "content", "📝", 7),
        ]
        with db_lock:
            c = db.cursor()
            for name, slug, icon, order_num in categories:
                c.execute(
                    runtime_mig.INSERT_IGNORE_SCENE_CATEGORY,
                    (name, slug, icon, order_num),
                )
            db.commit()
        set_meta_value("scene_category_seeded", "1")
        log.info("Seeded scene_category with 6 categories")
    except Exception as e:
        log.warning(f"Init scene_category data failed: {e}")


def _init_skill_category_data():
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        if get_meta_value("skill_category_seeded_v2") == "1":
            return
        categories = [
            ("AI辅助编码与评审", "ai-coding-review", "🤖", 1),
            ("应用发布", "app-release", "📦", 2),
            ("自动化测试", "auto-testing", "🧪", 3),
            ("持续集成CI", "ci", "🔧", 4),
            ("代码质量与安全", "code-quality", "🛡️", 5),
            ("容器与集群部署", "container-deploy", "☸️", 6),
            ("反馈闭环", "feedback-loop", "🔄", 7),
            ("IM", "im", "💬", 8),
            ("日志与诊断", "log-diagnostics", "🔍", 9),
            ("可观测性", "observability", "📊", 10),
            ("环境与脚手架", "scaffolding", "🏗️", 11),
            ("代码托管", "code-hosting", "📁", 12),
            ("浏览器验证", "browser-verify", "🌐", 13),
            ("会议", "meeting", "📅", 14),
            ("其他", "other", "📌", 15),
        ]
        with db_lock:
            c = db.cursor()
            for name, slug, icon, order_num in categories:
                c.execute(
                    mgmt_mig.INSERT_IGNORE_SKILL_CATEGORY,
                    (name, slug, icon, order_num),
                )
            db.commit()
        set_meta_value("skill_category_seeded_v2", "1")
        log.info("Seeded skill_category with 15 categories")
    except Exception as e:
        log.warning(f"Init skill_category data failed: {e}")


def _backfill_skill_category_id():
    try:
        from src.domains.mgmt import public as _mgmt_pub_cat
        from src.domains.runtime import public as _rt_pub_cat

        updated = _rt_pub_cat.backfill_skill_category_id(_mgmt_pub_cat.skill_category_map())
        if updated:
            log.info(f"Backfilled skill category_id: {updated} rows")
    except Exception as e:
        log.warning(f"Backfill skill category_id failed: {e}")


def _init_scene_market_data():
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        if get_meta_value("scene_market_seeded") == "1":
            return
        with db_lock:
            c = db.cursor()
            count = c.execute(mgmt_mig.SELECT_SCENE_MARKET__INIT_SCENE_MARKET_DATA_2).fetchone()[0]
            if count > 0:
                set_meta_value("scene_market_seeded", "1")
                return
            scene_map = {}
            try:
                c.execute(mgmt_mig.SELECT_SCENE_MARKET__INIT_SCENE_MARKET_DATA)
                for r in c.fetchall():
                    scene_map[r[0]] = r
            except Exception:
                pass
            if not scene_map:
                try:
                    c.execute(mgmt_mig.SELECT_DEVOPS_PIPELINE_SCENE__INIT_SCENE_MARKET_DATA)
                    for r in c.fetchall():
                        scene_map[r[0]] = r
                except Exception:
                    pass
            init_scenes = [
                ("harmony", "鸿蒙开发", 2, 0, "harmony-ecommerce", "鸿蒙应用开发场景，适合 HarmonyOS 应用开发", None),
                ("default", "通用开发", 1, 1, "hello-flask", "通用的全链路开发场景，从需求收集到部署运维，适合大多数项目", "default"),
                ("iac", "IaC开发", 4, 1, "tf-infra", "IaC 基础设施即代码开发场景，使用 Terraform 管理云资源", "iac"),
                ("skill-dev", "华为云Skill开发", 5, 1, "hello-skill", "华为云 Skill 开发场景，创建和发布华为云技能", "skill-dev"),
                ("cloud-native", "云原生开发", 3, 0, "micro-svc", "云原生开发场景，适合微服务和容器化项目", "cloud-native"),
                ("agent-dev", "Agent开发", 6, 0, "ai-interview-swarm", "Agent 开发场景，适合构建 AI Agent 项目", "agent-dev"),
                ("api-skill-dev", "通用Skill开发", 5, 0, "hello-skill", "通用 Skill 开发场景，创建和发布通用技能", "api-skill-dev"),
                ("blog-publish", "博客发布", 7, 0, "", "博客系统开发与发布场景", "blog-publish"),
            ]
            imported = 0
            for name, display_name, cat_id, featured, template, mkt_desc, src_scene_id in init_scenes:
                nodes_json = "[]"
                onboarding = "repo-onboarding"
                if src_scene_id and src_scene_id in scene_map:
                    row = scene_map[src_scene_id]
                    nodes_json = row[3] or "[]"
                    onboarding = row[4] or "repo-onboarding"
                c.execute(
                    mgmt_mig.INSERT_IGNORE_SCENE_MARKET,
                    (name, display_name, "1.0.0", mkt_desc, mkt_desc, "", cat_id,
                     featured, 0, "official", 0, template, nodes_json, onboarding),
                )
                imported += 1
            db.commit()
        set_meta_value("scene_market_seeded", "1")
        log.info(f"Seeded scene_market with {imported} scenes")
    except Exception as e:
        log.warning(f"Init scene_market data failed: {e}")


def _init_scene_skill_ref():
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        with db_lock:
            c = db.cursor()
            c.execute(mgmt_mig.SELECT_SCENE_SKILL_REF)
            stale_rows = c.fetchall()
            for ref_id, skill_name in stale_rows:
                c.execute(
                    runtime_mig.SELECT_SKILL,
                    (skill_name,),
                )
                sk_row = c.fetchone()
                if sk_row:
                    c.execute(
                        mgmt_mig.UPDATE_SCENE_SKILL_REF,
                        (sk_row[0], ref_id),
                    )
            if stale_rows:
                db.commit()
                log.info(f"Backfilled {len(stale_rows)} scene_skill_ref.skill_id")

            if get_meta_value("scene_skill_ref_seeded") == "1":
                return
            c.execute(mgmt_mig.SELECT_SCENE_MARKET)
            rows = c.fetchall()
            inserted = 0
            for scene_id, nodes_json in rows:
                if not nodes_json:
                    continue
                try:
                    nodes = json.loads(nodes_json)
                except Exception:
                    continue
                for node in (nodes or []):
                    skill_name = (node or {}).get("skill", "")
                    if not skill_name:
                        continue
                    skill_id = 0
                    c.execute(
                        runtime_mig.SELECT_SKILL__INIT_SCENE_SKILL_REF,
                        (skill_name,),
                    )
                    sk_row = c.fetchone()
                    if sk_row:
                        skill_id = sk_row[0]
                    c.execute(
                        mgmt_mig.INSERT_IGNORE_SCENE_SKILL_REF,
                        (scene_id, skill_id, skill_name),
                    )
                    inserted += c.rowcount
            db.commit()
        set_meta_value("scene_skill_ref_seeded", "1")
        log.info(f"Seeded scene_skill_ref with {inserted} skill references")
    except Exception as e:
        log.warning(f"Init scene_skill_ref failed: {e}")


def _init_skill_featured():
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        from src.domains.runtime.storage.skill_sync import FEATURED_OFFICIAL_SKILLS as featured_skills
        if get_meta_value("skill_featured_seeded") == "1":
            return
        with db_lock:
            c = db.cursor()
            updated = 0
            for skill_name in featured_skills:
                c.execute(
                    runtime_mig.UPDATE_SKILL,
                    (skill_name,),
                )
                updated += c.rowcount
            db.commit()
        set_meta_value("skill_featured_seeded", "1")
        log.info(f"Set is_featured=1 for {updated} official skills")
    except Exception as e:
        log.warning(f"Init skill featured failed: {e}")


_DEFAULT_ADMIN_PASSWORD = DEFAULT_ADMIN_PASSWORD
_ALLOW_DEFAULT_ADMIN_PASSWORD_ENV = "GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD"


def default_admin_password_active() -> bool:
    if _owned_skip("admin_accounts", "probe default admin password"):
        return False
    from src.domains.mgmt.admin.db import admin_default_password_active
    return admin_default_password_active("admin")


def check_default_admin_password_policy() -> str:
    try:
        if not default_admin_password_active():
            return ""
        _allowed = os.environ.get(_ALLOW_DEFAULT_ADMIN_PASSWORD_ENV, "").strip().lower() in ("1", "true", "yes", "on")
        from src.kernel.security_config import is_production
        if _allowed:
            log.warning(
                f"[SECURITY] 管理员仍在使用默认口令 '{_DEFAULT_ADMIN_PASSWORD}'，"
                f"{_ALLOW_DEFAULT_ADMIN_PASSWORD_ENV}=1 已显式放行启动（受限 token 仍强制先改密）"
            )
            return ""
        if not is_production():
            log.info(
                f"[SECURITY] 管理员仍在使用默认口令 '{_DEFAULT_ADMIN_PASSWORD}'（非生产环境；"
                f"首次登录仅签发受限 token，须先改密）"
            )
            return ""
        return (
            f"生产环境管理员仍在使用默认口令 '{_DEFAULT_ADMIN_PASSWORD}'："
            f"请设置 GRAPE_ADMIN_PASSWORD 或登录后立即改密；"
            f"确需保留请显式设置 {_ALLOW_DEFAULT_ADMIN_PASSWORD_ENV}=1"
        )
    except Exception as exc:
        log.critical(
            "[SECURITY] default admin password policy probe failed (fail-open, M1); "
            f"startup gate treated as not-in-use: {exc}")
        return ""


def append_default_admin_password_error(errors: list[str]) -> None:
    msg = check_default_admin_password_policy()
    if msg:
        errors.append(msg)


def _seed_admin_accounts():
    import hashlib
    from src.domains.mgmt.user.db import get_meta_value, set_meta_value
    from src.kernel import table_ownership as _table_own
    if _table_own.should_skip("admin_accounts"):
        log.info("[seed] admin_accounts owner=mgmt，非本域进程跳过种子")
        return
    _default_pwd = os.environ.get("GRAPE_ADMIN_PASSWORD") or _DEFAULT_ADMIN_PASSWORD
    try:
        with db_lock:
            c = db.cursor()
            c.execute(mgmt_mig.SELECT_ADMIN_ACCOUNTS)
            if c.fetchone()[0] == 0:
                _pw_hash = hashlib.sha256(_default_pwd.encode()).hexdigest()
                c.execute(mgmt_mig.INSERT_ADMIN_ACCOUNTS,
                          ("admin", _pw_hash))
                db.commit()
                _src = "GRAPE_ADMIN_PASSWORD env" if os.environ.get("GRAPE_ADMIN_PASSWORD") else f"default {_DEFAULT_ADMIN_PASSWORD}"
                log.info(f"Seeded default admin account: admin (password from {_src})")
                if _default_pwd == _DEFAULT_ADMIN_PASSWORD:
                    log.warning(
                        f"⚠️  SECURITY: Admin account using default password '{_DEFAULT_ADMIN_PASSWORD}'. "
                        "Set GRAPE_ADMIN_PASSWORD env var or change password after first login. "
                        "(meta admin_pwd_initial=1, frontend will prompt change on next login)"
                    )
        set_meta_value("admin_initialized", "1")
        if not get_meta_value("admin_pwd_initial"):
            set_meta_value("admin_pwd_initial", "1" if _default_pwd == _DEFAULT_ADMIN_PASSWORD else "0")
    except Exception as e:
        log.warning(f"Seed admin account failed: {e}")


_MIGRATE_LOCK_SLICE = 10
_MIGRATE_LOCK_TIMEOUT_ENV = "GRAPE_MIGRATE_LOCK_TIMEOUT"
_MIGRATE_LOCK_WAIT_WARN_ENV = "GRAPE_MIGRATE_LOCK_WAIT_WARN"


def _migrate_lock_timeout() -> float:
    try:
        v = float(os.environ.get(_MIGRATE_LOCK_TIMEOUT_ENV, "60") or 60)
        return v if v > 0 else 60.0
    except (TypeError, ValueError):
        return 60.0


def _migrate_lock_warn_threshold(total: float) -> float:
    try:
        v = float(os.environ.get(_MIGRATE_LOCK_WAIT_WARN_ENV, "") or 0)
    except (TypeError, ValueError):
        v = 0.0
    if v <= 0:
        v = min(30.0, max(5.0, total / 2.0))
    return v


def _query_lock_holder_info(dconn, lock_name: str) -> str:
    try:
        cur = dconn.cursor()
        cur.execute(
            "SELECT t.PROCESSLIST_ID, t.PROCESSLIST_HOST, t.PROCESSLIST_USER, "
            "t.PROCESSLIST_DB, t.PROCESSLIST_TIME, t.PROCESSLIST_STATE "
            "FROM performance_schema.metadata_locks ml "
            "JOIN performance_schema.threads t ON ml.OWNER_THREAD_ID = t.THREAD_ID "
            "WHERE ml.OBJECT_TYPE = 'USER LEVEL LOCK' AND ml.OBJECT_NAME = %s "
            "AND ml.LOCK_STATUS = 'GRANTED'",
            (lock_name,),
        )
        rows = cur.fetchall() or []
        return "; ".join(
            "processlist_id=%s host=%s user=%s db=%s time=%ss state=%s"
            % (r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows
        )
    except Exception:
        return ""


def _acquire_migrate_lock(dconn, name: str):
    total = _migrate_lock_timeout()
    threshold = _migrate_lock_warn_threshold(total)
    waited = 0.0
    next_warn = threshold
    while waited < total:
        slice_s = min(_MIGRATE_LOCK_SLICE, total - waited)
        cur = dconn.cursor()
        cur.execute("SELECT GET_LOCK(%s, %s)", (name, int(slice_s)))
        row = cur.fetchone()
        acquired = bool(row and row[0] == 1)
        waited += slice_s
        if acquired:
            if waited > _MIGRATE_LOCK_SLICE:
                log.info(f"migrate lock acquired: {name}（等待 {waited:.0f}s 后拿到）")
            else:
                log.info(f"migrate lock acquired: {name}（专用连接，finally 显式释放）")
            return True, waited
        if waited >= next_warn and waited < total:
            holder = _query_lock_holder_info(dconn, name)
            extra = f" holder: {holder}" if holder else " (performance_schema 不可用，无持锁者信息)"
            log.warning(f"migrate lock '{name}' 等待中 {waited:.0f}s（阈值 {threshold:.0f}s）{extra}")
            next_warn = waited + threshold
    return False, waited



MIGRATION_KINDS = ("safe", "backfill", "cleanup", "legacy-stamp")

_LEGACY_STAMP_VERSION = "202610300001"
_LEGACY_STAMP_NAME = "legacy-run-all-migrations"

# 迁移台账表名：读它与「表不存在=首次启动」的判定都用到，抽成常量避免字面量漂移。
_LEDGER_TABLE = "grape_t_schema_migrations"


@dataclass
class Migration:
    version: str
    name: str
    kind: str
    fn: Optional[Callable[[], None]] = None
    domains: tuple = ("mgmt",)
    post_check: Optional[Callable] = None

    def __post_init__(self):
        if self.kind not in MIGRATION_KINDS:
            raise ValueError(f"unknown migration kind: {self.kind}")
        if self.kind != "legacy-stamp" and not callable(self.fn):
            raise ValueError(f"migration {self.version} kind={self.kind} 缺 fn")


_MIGRATIONS: List[Migration] = []



LEGACY_TRACK_FROZEN = (
    "_ensure_case_insensitive_indexes",
    "_ensure_platform_storage_columns",
    "_migrate_a2a_idempotency_key",
    "_migrate_allow_signup_default",
    "_migrate_event_status_pending",
    "_migrate_issue_created_by",
    "_migrate_knowledge_dedup_and_ref",
    "_migrate_tables",
    "_migrate_whitelist_from_file",
)



_ACCOUNT_FK_USER_ID_COLS = (
    ("chat_agent_session", "user_id"),
    ("user_credentials", "user_id"),
    ("managed_repos", "host_user_id"),
    ("user_repos", "user_id"),
    ("agent_tasks", "user_id"),
    ("chat_conversations", "user_id"),
    ("feishu_onboard_task", "user_id"),
    ("scene_market", "source_user_id"),
    ("scene_likes", "user_id"),
    ("skill_likes", "user_id"),
    ("session_api_tokens", "user_id"),
    ("api_tokens", "user_id"),
    ("user_feedback", "user_id"),
    ("autopilot_subscriptions", "user_id"),
    ("org_member", "user_id"),
    ("org_invitation", "invitee_user_id"),
    ("audit_logs", "user_id"),
    ("takeover_sessions", "user_id"),
    ("exchange_codes", "user_id"),
    ("binding_tickets", "initiating_user_id"),
    ("binding_tickets", "original_user_id"),
    ("community_posts", "user_id"),
    ("community_comments", "user_id"),
    ("community_post_likes", "user_id"),
    ("obs_llm_usage", "user_id"),
    ("obs_llm_usage_archive", "user_id"),
    ("grape_t_credential_reveal_log", "user_id"),
    ("grape_t_credential_usage_log", "user_id"),
    ("grape_t_credential_usage_log", "initiating_actor_id"),
    ("external_identities", "grape_user_id"),
    ("issue", "user_id"),
    ("issue", "scene_user_id"),
    ("grape_t_patrol_findings", "owner"),
    ("issue", "release_approved_by"),
)



def _rebuild_table_text_columns(c, table, cols, text_cols) -> None:
    import re
    old = f"{table}__text_rebuild_old"
    c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))
    row = c.fetchone()
    ddl = (row[0] or "") if row else ""
    new_create = ddl
    for col in text_cols:
        _qmarks = chr(96) + chr(34) + chr(92) + "["
        _pat = "([" + _qmarks + "]?" + col + "[" + _qmarks + "]?\\s+)INTEGER\\b"
        new_create, _n = re.subn(_pat, lambda m: m.group(1) + "TEXT", new_create, count=1)
        if _n != 1:
            raise ValueError(f"{table}: DDL 中未找到 {col} INTEGER 列声明，重建中止")
    _destructive_ddl(c, f"DROP TABLE IF EXISTS {old}", kind_hint="cleanup")
    _destructive_ddl(c, f"ALTER TABLE {table} RENAME TO {old}", kind_hint="cleanup")
    c.execute(new_create)
    _names = ", ".join(r[1] for r in cols)
    _sel = ", ".join(f"CAST({col} AS TEXT)" if col in text_cols else col for col in (r[1] for r in cols))
    c.execute(f"INSERT INTO {table} ({_names}) SELECT {_sel} FROM {old}")
    _idx = c.execute("SELECT name, sql FROM sqlite_master "
                     f"WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (old,)).fetchall()
    _destructive_ddl(c, f"DROP TABLE {old}", kind_hint="cleanup")
    for _name, _sql in _idx:
        _sql = _sql.replace(f'"{old}"', f'"{table}"').replace(f"'{old}'", f"'{table}'")
        try:
            c.execute(_sql)
        except Exception:
            try:
                c.execute(f'DROP INDEX IF EXISTS "{_name}"')
                c.execute(_sql)
            except Exception:
                pass


def _normalize_account_fk_user_id_text(conn) -> int:
    from src.kernel.mysql_compat import get_db_backend
    if get_db_backend() != "sqlite":
        return _widen_mysql_account_fk_user_id_cols()
    c = conn.cursor()
    changed = 0
    rebuilt = 0
    for table, col in _ACCOUNT_FK_USER_ID_COLS:
        _cols = c.execute(f"PRAGMA table_info({table})").fetchall()
        if not _cols:
            continue
        _decl = next((r[2] or "" for r in _cols if r[1] == col), None)
        if _decl is None:
            continue
        _decl_u = _decl.strip().upper()
        if _decl_u == "TEXT" or any(_t in _decl_u for _t in ("CHAR", "CLOB")):
            changed += c.execute(
                f"UPDATE {table} SET {col} = CAST({col} AS TEXT) "
                f"WHERE typeof({col}) != 'text'").rowcount
            continue
        _rebuild_table_text_columns(c, table, _cols, (col,))
        rebuilt += 1
        continue
    if rebuilt:
        return -1
    return changed or 0


def _widen_mysql_account_fk_user_id_cols() -> int:
    from src.kernel.session_manager import db
    c = db.cursor()
    targets = []
    for table, col in _ACCOUNT_FK_USER_ID_COLS:
        c.execute(
            "SELECT IS_NULLABLE, DATA_TYPE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s "
            "AND (DATA_TYPE IN ('int','bigint','smallint','tinyint','mediumint') "
            "     OR DATA_TYPE = 'text')",
            (table, col))
        row = c.fetchone()
        if row:
            targets.append((table, col, row[0], row[1]))
    for table, col, nullable, dtype in targets:
        length = "191" if dtype == "text" else "36"
        suffix = " NOT NULL" if nullable == "NO" else ""
        c.execute(f"ALTER TABLE {table} MODIFY {col} VARCHAR({length}){suffix}")
    if targets:
        db.commit()
        log.info(f"account fk user_id widen: {len(targets)} col(s) -> VARCHAR (MySQL)")
    return len(targets)


_ORG_MYSQL_TEXT_COLS = (
    ("organization", "id", "VARCHAR(36)"),
    ("organization", "owner_id", "VARCHAR(36)"),
    ("org_member", "org_id", "VARCHAR(36)"),
    ("org_member", "invited_by", "VARCHAR(36)"),
    ("org_invitation", "org_id", "VARCHAR(36)"),
    ("org_invitation", "inviter_id", "VARCHAR(36)"),
    ("grape_t_org_dispatch", "org_id", "TEXT"),
    ("grape_t_org_context", "org_id", "TEXT"),
) + tuple((_t, "org_id", "TEXT") for _t in _ORG_ID_TABLES)

_ORG_TEXT_COLS = (
    ("organization", "owner_id"),
    ("org_member", "org_id"),
    ("org_member", "invited_by"),
    ("org_invitation", "org_id"),
    ("org_invitation", "inviter_id"),
    ("grape_t_org_dispatch", "org_id"),
    ("grape_t_org_context", "org_id"),
) + tuple((_t, "org_id") for _t in _ORG_ID_TABLES)


_ORG_TEXT_MIGRATION_VERSION = "202611190100"


def _widen_mysql_org_ids(conn=None) -> int:
    from src.kernel.session_manager import db as _pdb
    conn = conn if conn is not None else _pdb
    c = conn.cursor()
    altered = 0
    rewritten = 0
    view_tables = []
    for table, col, target in _ORG_MYSQL_TEXT_COLS:
        c.execute("SELECT TABLE_TYPE FROM information_schema.TABLES "
                  "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
        trow = c.fetchone()
        if not trow:
            continue
        if str(trow[0]).upper() != "BASE TABLE":
            view_tables.append(table)
            continue
        c.execute(
            "SELECT IS_NULLABLE, DATA_TYPE, COLUMN_DEFAULT FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
            (table, col))
        row = c.fetchone()
        if not row:
            continue
        nullable, dtype, default = row[0], (row[1] or "").lower(), row[2]
        if dtype not in ("char", "varchar", "tinytext", "text", "mediumtext", "longtext"):
            suffix = " NOT NULL" if nullable == "NO" else ""
            if default not in (None, "") and target.lower().startswith("varchar"):
                suffix += f" DEFAULT '{default}'"
            if not _destructive_ddl(c, f"ALTER TABLE {table} MODIFY {col} {target}{suffix}"):
                raise RuntimeError(
                    f"org text normalize: ALTER {table}.{col} 被 cleanup 门槛拦下"
                    "（本实例版本落后于 meta.min_code_version）→ 本次不盖章，下版本重试")
            c.execute(
                "SELECT DATA_TYPE FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (table, col))
            got = str((c.fetchone() or [""])[0] or "").lower()
            if got not in ("char", "varchar", "tinytext", "text", "mediumtext", "longtext"):
                log.error(f"org text normalize (MySQL): {table}.{col} ALTER 后仍为 {got or '?'}")
                raise RuntimeError(
                    f"org text normalize: {table}.{col} MODIFY 未生效（仍为 {got or '?'}）"
                    "→ 本次不盖章，下次启动重试")
            altered += 1
            log.info(f"org text normalize (MySQL): {table}.{col} {dtype} -> {target}{suffix}")
        c.execute(f"SELECT 1 FROM {table} WHERE {col}='0' OR {col} IS NULL LIMIT 1")
        if c.fetchone():
            c.execute(f"UPDATE {table} SET {col}='' WHERE {col}='0' OR {col} IS NULL")
            rewritten += getattr(c, "rowcount", 0) or 0
    if view_tables:
        log.info("org text normalize (MySQL): 跳过 %d 张跨域视图 %s（非本域 owner，"
                 "由 owner 域进程转换，视图侧需 sync_domain_views 重建）",
                 len(set(view_tables)), sorted(set(view_tables)))
    if altered:
        log.info(f"org text normalize (MySQL): {altered} column(s) widened, "
                 f"{rewritten} sentinel row(s) rewritten")
    return altered


def _org_columns_not_text(conn=None) -> list:
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db as _pdb
    conn = conn if conn is not None else _pdb
    c = conn.cursor()
    bad = []
    if get_db_backend() == "mysql":
        from src.api.uuid_pk_migration import _mysql_column_meta, _mysql_string_adequate
        for table, col, target in _ORG_MYSQL_TEXT_COLS:
            row = _mysql_column_meta(c, table, col, base_table_only=True)
            if row and not _mysql_string_adequate(row[1], row[2], target):
                bad.append((table, col, row[1]))
        return bad
    for table, col, _target in _ORG_MYSQL_TEXT_COLS:
        cols = c.execute(f"PRAGMA table_info({table})").fetchall()
        decl = next((r[2] or "" for r in cols if r[1] == col), None)
        if decl is not None and decl.strip().upper() not in ("TEXT",) \
                and "CHAR" not in decl.upper() and "CLOB" not in decl.upper():
            bad.append((table, col, decl))
    return bad


def _mysql_view_base_table(c, table: str):
    import re as _re_vbt
    from src.api.uuid_pk_migration import _mysql_table_type
    try:
        if _mysql_table_type(c, table) != "VIEW":
            return None
        c.execute(
            "SELECT VIEW_DEFINITION FROM information_schema.VIEWS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
        vdef = (c.fetchone() or [""])[0] or ""
        m = _re_vbt.search(r"\bfrom\s+`?(\w+)`?\.`?(\w+)`?", vdef, _re_vbt.I)
        if m:
            return (m.group(1), m.group(2))
        m = _re_vbt.search(r"\bfrom\s+`?(\w+)`?", vdef, _re_vbt.I)
        if m:
            return (None, m.group(1))
    except Exception:
        return None
    return None


def _rebuild_issue_ident_columns_integer(c, cols, ident_cols) -> None:
    import re
    table = "issue"
    old = f"{table}__ident_int_rebuild_old"
    c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))
    row = c.fetchone()
    ddl = (row[0] or "") if row else ""
    if not ddl:
        return
    new_create = ddl
    for col in ident_cols:
        _qmarks = chr(96) + chr(34) + chr(92) + "["
        _pat = "([" + _qmarks + "]?" + col + "[" + _qmarks + "]?\\s+)TEXT\\b"
        new_create, _n = re.subn(_pat, lambda m: m.group(1) + "INTEGER", new_create, count=1)
        if _n != 1:
            raise ValueError(f"{table}: DDL 中未找到 {col} TEXT 列声明，重建中止")
    _destructive_ddl(c, f"DROP TABLE IF EXISTS {old}", kind_hint="cleanup")
    _destructive_ddl(c, f"ALTER TABLE {table} RENAME TO {old}", kind_hint="cleanup")
    c.execute(new_create)
    _names = ", ".join(r[1] for r in cols)
    c.execute(f"INSERT INTO {table} ({_names}) SELECT {_names} FROM {old}")
    _idx = c.execute("SELECT name, sql FROM sqlite_master "
                     f"WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (old,)).fetchall()
    _destructive_ddl(c, f"DROP TABLE {old}", kind_hint="cleanup")
    for _name, _sql in _idx:
        _sql = _sql.replace(f'"{old}"', f'"{table}"').replace(f"'{old}'", f"'{table}'")
        try:
            c.execute(_sql)
        except Exception:
            try:
                c.execute(f'DROP INDEX IF EXISTS "{_name}"')
                c.execute(_sql)
            except Exception:
                pass


def _widen_mysql_issue_ident_cols() -> int:
    from src.kernel.session_manager import db
    c = db.cursor()
    c.execute(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='issue'")
    if not c.fetchone()[0]:
        return 0
    c.execute("SELECT DATABASE()")
    _cur_db = (c.fetchone() or [""])[0]
    _base = _mysql_view_base_table(c, "issue")
    if _base:
        _bs, _bt = _base
        _sch = _bs or _cur_db
        _qual = f"`{_bs}`.`{_bt}`" if _bs else f"`{_bt}`"
        log.warning(f"issue ident widen: 'issue' is a VIEW -> base table {_qual} "
                    f"(cross-schema DEFINER view; ALTER on view name errors 1347)")
    else:
        _sch = _cur_db
        _bt = "issue"
        _qual = "`issue`"
    targets = []
    for col in _TEXT_IDENT_COLS:
        c.execute(
            "SELECT IS_NULLABLE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s "
            "AND DATA_TYPE IN ('int','bigint','smallint','tinyint','mediumint')",
            (_sch, _bt, col))
        row = c.fetchone()
        if row:
            targets.append((col, row[0]))
    for col, nullable in targets:
        suffix = " NOT NULL" if nullable == "NO" else ""
        c.execute(f"ALTER TABLE {_qual} MODIFY {col} VARCHAR(191){suffix}")
    if targets:
        db.commit()
        log.info(f"issue ident widen: {len(targets)} col(s) -> VARCHAR(191) (MySQL)")
    return len(targets)


def _normalize_issue_number_text(conn) -> int:
    from src.kernel.mysql_compat import get_db_backend
    if get_db_backend() != "sqlite":
        return _widen_mysql_issue_ident_cols()
    c = conn.cursor()
    _cols = c.execute("PRAGMA table_info(issue)").fetchall()
    if not _cols:
        return 0
    changed = 0
    rebuilt = False
    for _col in _TEXT_IDENT_COLS:
        _decl = next((r[2] or "" for r in _cols if r[1] == _col), None)
        if _decl is None:
            continue
        if _decl.strip().upper() in ("INTEGER", "INT", "BIGINT", "SMALLINT",
                                     "MEDIUMINT", "TINYINT"):
            continue
        _rebuild_issue_ident_columns_integer(c, _cols, (_col,))
        rebuilt = True
    if rebuilt:
        return -1
    return changed or 0


def _normalize_whitelist_null_literals(c):
    for col in ("github_username", "gitcode_username"):
        try:
            c.execute(mgmt_mig.login_whitelist_clear_null_literal(col))
        except Exception as e:
            log.warning(f"_normalize_whitelist_null_literals({col}) failed: {e}")


_TEXT_IDENT_COLS = ("issue_number", "parent_issue_number")

_LEGACY_DOMAIN_LABELS = {
    "202611020003": ("runtime",),
    "202611040002": ("runtime",),
    "202611040003": ("runtime",),
    "202611060004": ("runtime",),
    "202611070001": ("runtime",),
    "202611080004": ("runtime",),
    "202611100001": ("runtime",),
    "202611182015": ("runtime",),
    "202611110004": ("runtime",),
    "202611110006": ("runtime",),
    "202611130001": ("runtime",),
    "202611140003": ("runtime",),
    "202611150007": ("runtime",),
    "202611150008": ("runtime",),
    "202611160007": ("runtime",),
    "202611160020": ("runtime",),
    "202611220001": ("runtime",),
    "202611170043": ("runtime",),
    "202611170045": ("runtime",),
    "202611030003": ("insight",),
}

def register_migration(version: str, name: str, kind: str,
                       fn: Optional[Callable[[], None]] = None,
                       domains: Optional[tuple] = None,
                       post_check: Optional[Callable] = None) -> Migration:
    _doms = tuple(domains) if domains else _LEGACY_DOMAIN_LABELS.get(version, ("mgmt",))
    mig = Migration(version=version, name=name, kind=kind, fn=fn, domains=_doms,
                    post_check=post_check)
    if any(m.version == version for m in _MIGRATIONS):
        _prev = next(m.name for m in _MIGRATIONS if m.version == version)
        log.error(
            f"迁移版本号撞号: {version} 已被 {_prev} 占用，本迁移 {name} 将被版本表"
            f"判为「已执行」而永久跳过。改用未占用号（日期+序号顺延，先对"
            f" weekly-10 注册表核号）后再提交。")
    _MIGRATIONS.append(mig)
    _MIGRATIONS.sort(key=lambda m: m.version)
    return mig


def _fn_uuid_pk_grape_accounts_and_user_id_cols():
    from src.api.uuid_pk_migration import UuidPkMigration
    UuidPkMigration(
        pk_table="grape_accounts",
        uid_widen_cols=("user_id", "grape_user_id", "owner_user_id",
                        "source_user_id", "host_user_id",
                        "owner", "release_approved_by"),
    ).run()

register_migration(
    version="202611120003",
    name="uuid-pk-grape-accounts-and-user-id-cols",
    kind="safe",
    fn=_fn_uuid_pk_grape_accounts_and_user_id_cols,
)

def _fn_create_grape_t_patrol_findings() -> None:
    with db_lock:
        db.execute(_PATROL_FINDINGS_DDL)
        db.commit()


def _ensure_platform_storage_columns():
    try:
        import re as _re
        from src.domains.runtime.vcs.platform_card import list_vcs_platforms, get_platform_card
        with db_lock:
            c = db.cursor()
            cols = {r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}
            for provider in (list_vcs_platforms() or []):
                card = get_platform_card(provider)
                if card is None:
                    continue
                for col in (card.token_storage_field, card.webhook_token_field):
                    if not col or col in cols:
                        continue
                    if not _re.match(r'^[a-z_]+$', col):
                        log.warning(f"Invalid managed_repos storage column '{col}' for {provider}, skipping")
                        continue
                    try:
                        c.execute(mgmt_mig.managed_repos_add_column(col))
                        cols.add(col)
                        log.info(f"Added managed_repos storage column: {col} (provider={provider})")
                    except Exception as e:
                        log.warning(f"Failed to add storage column {col} (provider={provider}): {e}")
            db.commit()
    except Exception as e:
        log.warning(f"_ensure_platform_storage_columns failed: {e}")


def _fn_github_bot_username_to_card() -> None:
    import json as _json
    from src.kernel.session_manager import db as _db, db_lock as _dl
    from src.domains.mgmt.user.db import get_meta_value, set_meta_value
    _old = (get_meta_value("global_bot_github_username") or "").strip()
    if not _old:
        return
    with _dl:
        c = _db.cursor()
        row = c.execute(runtime_mig.SELECT_META__FN_GITHUB_BOT_USERNAME_TO_CA).fetchone()
        cards = _json.loads(row[0]) if row and row[0] else {}
        gh = dict(cards.get("github") or {})
        if str(gh.get("bot_username") or "").strip():
            return
        gh["bot_username"] = _old
        cards["github"] = gh
        c.execute(runtime_mig.UPSERT_META,
                  (_json.dumps(cards, ensure_ascii=False),))
        _db.commit()
    try:
        from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache
        invalidate_platform_card_cache()
    except Exception:
        pass
    from src.kernel.config import log
    log.info(f"migrate global_bot_github_username -> github card bot_username: {_old}")


register_migration(
    version="202611150006",
    name="github-bot-username-to-card",
    kind="safe",
    fn=_fn_github_bot_username_to_card,
)

register_migration(
    version="202611150005",
    name="login-whitelist-row-columns",
    kind="safe",
    fn=_fn_login_whitelist_row_columns,
)


def _fn_ensure_im_channel_tables() -> None:
    from src.kernel.session_manager import db as _c_db, db_lock as _c_lock
    from src.domains.runtime.im.engine_wiring import (ensure_channel_schema,
                                                      ensure_notify_outbox_schema)
    with _c_lock:
        ensure_channel_schema(_c_db)
        ensure_notify_outbox_schema(_c_db)
        _c_db.commit()


register_migration(
    version="202611184000",
    name="ensure-im-channel-tables",
    kind="safe",
    fn=_fn_ensure_im_channel_tables,
)


def _fn_repo_platforms_scheme() -> None:
    from src.kernel.session_manager import db as _c_db, db_lock as _c_lock
    with _c_lock:
        _ensure_column(_c_db.cursor(), "grape_t_repo_platforms",
                       "scheme", "TEXT DEFAULT ''")
        _ensure_column(_c_db.cursor(), "grape_t_repo_platforms",
                       "pr_web_path", "TEXT DEFAULT ''")
        _c_db.commit()


register_migration(
    version="202612240009",
    name="repo-platforms-scheme-prweb-column",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_repo_platforms_scheme,
)


def _fn_repo_platforms_webhook_secret_columns() -> None:
    from src.kernel.session_manager import db as _c_db, db_lock as _c_lock
    with _c_lock:
        _ensure_column(_c_db.cursor(), "grape_t_repo_platforms",
                       "webhook_secret_mode", "TEXT DEFAULT ''")
        _ensure_column(_c_db.cursor(), "grape_t_repo_platforms",
                       "webhook_path_b", "INTEGER DEFAULT 0")
        _c_db.commit()


register_migration(
    version="202612310001",
    name="repo-platforms-webhook-secret-columns",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_repo_platforms_webhook_secret_columns,
)


def _fn_repo_platforms_create_repo_options() -> None:
    from src.kernel.session_manager import db as _c_db, db_lock as _c_lock
    with _c_lock:
        _ensure_column(_c_db.cursor(), "grape_t_repo_platforms",
                       "create_repo_options", "INTEGER DEFAULT 0")
        _c_db.commit()


register_migration(
    version="202611202001",
    name="repo-platforms-create-repo-options",
    kind="safe",
    fn=_fn_repo_platforms_create_repo_options,
)


def _fn_create_repo_credentials_table() -> None:
    with db_lock:
        db.execute(_REPO_CREDENTIALS_DDL)
        db.commit()


register_migration(
    version="202611150003",
    name="create-repo-credentials-table",
    kind="safe",
    fn=_fn_create_repo_credentials_table,
)


def backfill_gitee_gitlab_token_columns_to_rc() -> int:
    from src.kernel.id_gen import uuid7_str
    _GL_COLS = ("bot_gitee_token", "gitee_webhook_token",
                "bot_gitlab_token", "gitlab_webhook_token")
    n = 0
    per_col: dict = {}
    try:
        from src.domains.mgmt.user.db import _encrypt_repo_secret, _decrypt_repo_secret
    except Exception as e:
        log.warning(f"F4 backfill: crypto import failed, skip: {e}")
        return 0
    with db_lock:
        c = db.cursor()
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}
        except Exception as e:
            log.warning(f"F4 backfill: managed_repos column probe failed, skip: {e}")
            return 0
        for col in _GL_COLS:
            if col not in cols:
                per_col[col] = 0
                continue
            _ct = "bot" if col.startswith("bot_") else "webhook"
            rows = c.execute(mgmt_mig.managed_repos_select_column(col)).fetchall()
            k = 0
            for rk, val in rows:
                try:
                    _norm = _encrypt_repo_secret(_decrypt_repo_secret(val or ""))
                except Exception as _de:
                    log.warning(f"F4 backfill: decrypt failed for {rk}.{col}, raw copy: {_de}")
                    _norm = val or ""
                cur = c.execute(
                    insight_mig.INSERT_IGNORE_GRAPE_T_REPO_CREDENTIALS,
                    (uuid7_str(), rk, _ct, _norm))
                k += cur.rowcount
            per_col[col] = k
            n += k
        db.commit()
    if n:
        log.info(f"F4 backfill gitee/gitlab token columns -> grape_t_repo_credentials: "
                 f"{per_col} (rows filled={n})")
    return n


def _fn_backfill_gitee_gitlab_token_columns() -> None:
    backfill_gitee_gitlab_token_columns_to_rc()


register_migration(
    version="202611150004",
    name="backfill-gitee-gitlab-token-cols-to-rc",
    kind="safe",
    fn=_fn_backfill_gitee_gitlab_token_columns,
)

register_migration(
    version="202611020001",
    name="create-patrol-findings-table",
    kind="safe",
    fn=_fn_create_grape_t_patrol_findings,
)


def _fn_task_liveness_index_and_revived_at() -> None:
    with db_lock:
        c = db.cursor()
        try:
            _ensure_column(c, "agent_tasks", "revived_at", "TEXT DEFAULT NULL")
            db.commit()
        except Exception as e:
            log.warning(f"agent_tasks.revived_at migration failed: {e}")


register_migration(
    version="202611080004",
    name="task-liveness-revived-at",
    kind="safe",
    fn=_fn_task_liveness_index_and_revived_at,
)


def _fn_create_grape_t_merge_gate_log() -> None:
    with db_lock:
        db.execute(_MERGE_GATE_LOG_DDL)
        db.commit()


register_migration(
    version="202611100002",
    name="create-merge-gate-log-table",
    kind="safe",
    fn=_fn_create_grape_t_merge_gate_log,
)


def _fn_add_agent_tasks_trace_context() -> None:
    with db_lock:
        c = db.cursor()
        if not _is_base_table(c, "agent_tasks"):
            log.info("agent_tasks 在本库为跨库视图，trace_context 归属 owner 基表，跳过 ALTER")
            return
        _ensure_column(c, "agent_tasks", "trace_context", "TEXT",
                       allow_copy=True, strict=True)
        db.commit()


register_migration(
    version="202611100001",
    name="add-agent-tasks-trace-context",
    kind="safe",
    fn=_fn_add_agent_tasks_trace_context,
)


def _fn_create_branch_guard_state() -> None:
    with db_lock:
        db.execute(_BRANCH_GUARD_STATE_DDL)
        db.commit()


def _fn_create_branch_guard_state_v2() -> None:
    _fn_create_branch_guard_state()
    _fn_add_branch_guard_pending_columns()


register_migration(
    version="202611110001",
    name="create-branch-guard-state-table",
    kind="safe",
    fn=_fn_create_branch_guard_state_v2,
)


def _fn_add_branch_guard_pending_columns() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "branch_guard_state", "pending_expected_sha",
                       "VARCHAR(64) NOT NULL DEFAULT ''")
        _ensure_column(c, "branch_guard_state", "pending_prev_sha",
                       "VARCHAR(64) NOT NULL DEFAULT ''")
        db.commit()


register_migration(
    version="202611060002",
    name="add-branch-guard-pending-columns",
    kind="safe",
    fn=_fn_add_branch_guard_pending_columns,
)


def _fn_add_ap_exec_agent_task_id() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "autopilot_executions", "agent_task_id", "TEXT DEFAULT NULL")
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_ap_exec_agent_task "
            "ON autopilot_executions(agent_task_id)")
        db.commit()


register_migration(
    version="202611182015",
    name="add-autopilot-exec-agent-task-id",
    kind="safe",
    fn=_fn_add_ap_exec_agent_task_id,
)


def _fn_create_credential_usage_log_table() -> None:
    with db_lock:
        db.execute(_CUL_DDL)
        try:
            db.execute(runtime_mig.ALTER_GRAPE_T_CREDENTIAL_USAGE_LOG)
        except Exception:
            pass
        db.execute("CREATE INDEX IF NOT EXISTS idx_cul_credential_id "
                   "ON grape_t_credential_usage_log (credential_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_cul_repo_key "
                   "ON grape_t_credential_usage_log (repo_key)")
        db.commit()


def _fn_repair_agent_tasks_trace_context() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "agent_tasks", "trace_context", "TEXT",
                       allow_copy=True, strict=True)
        db.commit()


def _fn_create_system_credentials_table() -> None:
    with db_lock:
        db.execute(_SC_DDL)
        db.execute("CREATE INDEX IF NOT EXISTS idx_sc_cred_type "
                   "ON grape_t_system_credentials (cred_type)")
        db.commit()

def _fn_issue_state_scene_user_id_text_normalize() -> None:
    from src.kernel.mysql_compat import get_db_backend
    if get_db_backend() != "mysql":
        return
    from src.kernel.session_manager import db
    c = db.cursor()
    c.execute(
        "SELECT DATA_TYPE FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='issue_state' "
        "AND COLUMN_NAME='scene_user_id'")
    row = c.fetchone()
    if row and row[0] not in ("varchar", "char"):
        c.execute(runtime_mig.ALTER_ISSUE_STATE)
    if row:
        c.execute(runtime_mig.UPDATE_ISSUE_STATE)
    c.execute(
        "SELECT DATA_TYPE, IS_NULLABLE FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='unified_user_mapping' "
        "AND COLUMN_NAME='dingtalk_user_id' AND DATA_TYPE='text'")
    row = c.fetchone()
    if row:
        suffix = " NOT NULL" if row[1] == "NO" else ""
        c.execute(mgmt_mig.unified_user_mapping_widen_dingtalk(suffix))
    db.commit()

register_migration(
    version="202611140001",
    name="create-credential-usage-log-table",
    kind="safe",
    fn=_fn_create_credential_usage_log_table,
)

register_migration(
    version="202611140002",
    name="create-system-credentials-table",
    kind="safe",
    fn=_fn_create_system_credentials_table,
)

register_migration(
    version="202611140003",
    name="repair-agent-tasks-trace-context",
    kind="safe",
    fn=_fn_repair_agent_tasks_trace_context,
)

register_migration(
    version="202611140004",
    name="issue-state-scene-user-id-text-normalize",
    kind="safe",
    fn=_fn_issue_state_scene_user_id_text_normalize,
)


def _fn_repair_ap_exec_agent_task_id() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "autopilot_executions", "agent_task_id", "TEXT DEFAULT NULL")
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_ap_exec_agent_task "
            "ON autopilot_executions(agent_task_id)")
        db.commit()


register_migration(
    version="202611130001",
    name="repair-autopilot-exec-agent-task-id",
    kind="safe",
    fn=_fn_repair_ap_exec_agent_task_id,
)


def _fn_create_autopilot_executions_table() -> None:
    if _owned_skip("autopilot_executions", "create table"):
        return
    conn = _migration_conn("runtime")
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        if not _table_present(c, "autopilot_executions"):
            c.execute(_AUTOPILOT_EXECUTIONS_DDL)
        for _col, _ddl in (
            ("agent_type", "TEXT DEFAULT ''"),
            ("findings_json", "MEDIUMTEXT DEFAULT ''"),
            ("agent_task_id", "TEXT DEFAULT NULL"),
            ("params_json", "MEDIUMTEXT DEFAULT ''"),
            ("notified", "INTEGER NOT NULL DEFAULT 0"),
        ):
            _ensure_column(c, "autopilot_executions", _col, _ddl, strict=True)
        for _idx in (
            "CREATE INDEX IF NOT EXISTS idx_autopilot_exec_task "
            "ON autopilot_executions(task_id)",
            "CREATE INDEX IF NOT EXISTS idx_autopilot_exec_status "
            "ON autopilot_executions(status)",
            "CREATE INDEX IF NOT EXISTS idx_ap_exec_agent_task "
            "ON autopilot_executions(agent_task_id)",
        ):
            c.execute(_idx)
        conn.commit()


def _postcheck_autopilot_executions_table() -> None:
    conn = _migration_conn("runtime")
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        if not _base_table_present(c, "autopilot_executions"):
            raise RuntimeError(
                "202611240010 post_check 未收敛：runtime owner 库缺 autopilot_executions "
                "基表（_owned_skip 跳过 / 回落进程库未命中），不盖章，待 owner 进程重试")


register_migration(
    version="202611240010",
    name="create-autopilot-executions-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_create_autopilot_executions_table,
    post_check=_postcheck_autopilot_executions_table,
)


def _fn_rebuild_grape_t_patrol_findings_unique() -> None:
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='grape_t_patrol_findings'")
        row = c.fetchone()
        create_sql = (row[0] or "") if row else ""
        if "grape_t_patrol_findings" not in create_sql:
            return
        if "UNIQUE(kind,task_id,issue_id,event_seq)" in create_sql.replace(" ", ""):
            return
        db.execute(mgmt_mig.ALTER_GRAPE_T_PATROL_FINDINGS)
        db.execute(_PATROL_FINDINGS_DDL)
        db.execute(mgmt_mig.INSERT_GRAPE_T_PATROL_FINDINGS)
        db.execute("DROP TABLE grape_t_patrol_findings_old")
        db.commit()


register_migration(
    version="202611020002",
    name="rebuild-patrol-findings-unique-with-issue-id",
    kind="safe",
    fn=_fn_rebuild_grape_t_patrol_findings_unique,
)


def _fn_add_agent_runtimes_role_tags() -> None:
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass
    conn = _migration_conn("runtime", default=db)
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        if is_mysql:
            c.execute(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='agent_runtimes'"
                " AND COLUMN_NAME='role_tags'")
            if c.fetchone()[0]:
                return
            c.execute(runtime_mig.ALTER_AGENT_RUNTIMES)
            conn.commit()
        else:
            c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_runtimes'")
            row = c.fetchone()
            if not row or "role_tags" in (row[0] or ""):
                return
            conn.execute(runtime_mig.ALTER_AGENT_RUNTIMES__FN_ADD_AGENT_RUNTIMES_ROLE_T)
            conn.commit()


register_migration(
    version="202611030001",
    name="issue658_agent_runtimes_role_tags",
    kind="safe",
    fn=_fn_add_agent_runtimes_role_tags,
)


def _fn_add_agent_runtimes_model() -> None:
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass
    with db_lock:
        c = db.cursor()
        if is_mysql:
            for col in ("model_name", "model_source", "model_reported_at"):
                _ensure_column(c, "agent_runtimes", col, "TEXT DEFAULT ''",
                               allow_copy=True, strict=True)
            db.commit()
        else:
            c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_runtimes'")
            row = c.fetchone()
            ddl = (row[0] or "") if row else ""
            if not row:
                return
            for col in ("model_name", "model_source", "model_reported_at"):
                if col not in ddl:
                    db.execute(runtime_mig.agent_runtimes_add_column(col))
            db.commit()


register_migration(
    version="202611070001",
    name="issue865_agent_runtimes_model",
    kind="safe",
    fn=_fn_add_agent_runtimes_model,
)


def _fn_add_obs_llm_usage_engine_index() -> None:
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass
    _idx = "idx_obs_llm_engine_model"
    with db_lock:
        c = db.cursor()
        if is_mysql:
            c.execute(
                "SELECT COUNT(*) FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='obs_llm_usage' "
                "AND INDEX_NAME=%s", (_idx,))
            if c.fetchone()[0]:
                return
            c.execute(
                f"CREATE INDEX {_idx} ON obs_llm_usage "
                "(engine_id, model_key(64), model_raw(64), created_at(32))")
            db.commit()
        else:
            c.execute("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (_idx,))
            if c.fetchone():
                return
            c.execute(
                f"CREATE INDEX {_idx} ON obs_llm_usage "
                "(engine_id, model_key, model_raw, created_at)")
            db.commit()


register_migration(
    version="202611030003",
    name="perf_obs_llm_usage_engine_index",
    kind="safe",
    fn=_fn_add_obs_llm_usage_engine_index,
)


def _backfill_scene_rows_skill_id(rows: list, update_sql: str) -> int:
    from src.domains.mgmt.user.db import resolve_skill_id
    updated = 0
    for row_id, repo_key, uid, nodes_json in rows:
        try:
            nodes = json.loads(nodes_json or "[]")
        except Exception as e:
            log.warning(f"issue979 backfill: bad nodes_json (row={row_id}): {e}")
            continue
        if not isinstance(nodes, list) or not nodes:
            continue
        changed = False
        for n in nodes:
            if not isinstance(n, dict):
                continue
            _name = n.get("skill") or ""
            if not _name or n.get("skill_id"):
                continue
            sid = resolve_skill_id(_name, repo_key=repo_key or "", user_id=uid or 0,
                                   allow_user=False)
            if sid:
                n["skill_id"] = int(sid)
                changed = True
        if changed:
            try:
                with db_lock:
                    db.cursor().execute(update_sql,
                                        (json.dumps(nodes, ensure_ascii=False), row_id))
                    db.commit()
                updated += 1
            except Exception as e:
                log.warning(f"issue979 backfill: write back failed (row={row_id}): {e}")
    return updated


def _fn_scene_nodes_skill_id_backfill() -> None:
    with db_lock:
        c = db.cursor()
        c.execute(
            mgmt_mig.SELECT_DEVOPS_PIPELINE_SCENE)
        scene_rows = c.fetchall() or []
        try:
            c.execute(mgmt_mig.SELECT_SCENE_MARKET__FN_SCENE_NODES_SKILL_ID_BACK)
            market_rows = c.fetchall() or []
        except Exception as e:
            log.warning(f"issue979 backfill: scene_market read failed: {e}")
            market_rows = []
    normalized = []
    for row_id, repo_key, nodes_json, created_by in scene_rows:
        uid = 0
        if created_by:
            try:
                with db_lock:
                    r2 = db.cursor().execute(
                        mgmt_mig.SELECT_UNIFIED_USER_MAPPING,
                        (created_by,)).fetchone()
                if r2:
                    uid = int(r2[0] or 0)
            except Exception as e:
                log.warning(f"issue979 backfill: created_by lookup failed "
                            f"(row={row_id}, user={created_by}): {e}")
        normalized.append((row_id, repo_key or "", uid, nodes_json))
    _backfill_scene_rows_skill_id(
        normalized, mgmt_mig.UPDATE_DEVOPS_PIPELINE_SCENE)
    _backfill_scene_rows_skill_id(
        [(row_id, repo_key or "", int(source_user_id or 0), nodes_json)
         for row_id, repo_key, source_user_id, nodes_json in market_rows],
        mgmt_mig.UPDATE_SCENE_MARKET)


register_migration(
    version="202611040001",
    name="issue979_scene_nodes_skill_id_backfill",
    kind="backfill",
    fn=_fn_scene_nodes_skill_id_backfill,
)


def _fn_add_issue_repo_created_index() -> None:
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass
    _idx = "idx_issue_repo_created"
    with db_lock:
        c = db.cursor()
        if is_mysql:
            c.execute(
                "SELECT COUNT(*) FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='issue' "
                "AND INDEX_NAME=%s", (_idx,))
            if c.fetchone()[0]:
                return
            c.execute(
                f"CREATE INDEX {_idx} ON issue (repo_key(64), created_at(32))")
            db.commit()
        else:
            c.execute("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (_idx,))
            if c.fetchone():
                return
            c.execute(f"CREATE INDEX {_idx} ON issue (repo_key, created_at)")
            db.commit()


register_migration(
    version="202611040002",
    name="perf_issue_repo_created_index",
    kind="safe",
    fn=_fn_add_issue_repo_created_index,
)


def _fn_add_issue_status_priority_index() -> None:
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass
    from src.domains.runtime.routes.issues import _status_order_sql
    _expr = _status_order_sql()
    _idx = "idx_issue_repo_statuspri_time"
    with db_lock:
        c = db.cursor()
        if is_mysql:
            try:
                c.execute(
                    "SELECT COUNT(*) FROM information_schema.statistics "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='issue' "
                    "AND INDEX_NAME=%s", (_idx,))
                if c.fetchone()[0]:
                    return
                c.execute(
                    f"CREATE INDEX {_idx} ON issue (repo_key(64), ({_expr}), created_at(32))")
                db.commit()
            except Exception as e:
                log.warning(
                    f"{_idx} 建索引失败（MySQL 函数索引需 >= 8.0.13，跳过；"
                    f"默认排序深页由偏移护栏兜底）: {e}")
            return
        c.execute("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (_idx,))
        if c.fetchone():
            return
        c.execute(f"CREATE INDEX {_idx} ON issue (repo_key, {_expr}, created_at DESC)")
        db.commit()


register_migration(
    version="202611040003",
    name="perf_issue_status_priority_index",
    kind="safe",
    fn=_fn_add_issue_status_priority_index,
)


_TERMINAL_BACKFILL_BATCH = 500
_TERMINAL_EVENT_STATUSES_1105 = ("completed", "failed", "cancelled")


def _backfill_events_terminal_completed_at(conn=None, *, terminals,
                                           prefer_updated_at: bool = False) -> None:
    if conn is None:
        conn = db
    _mysql = _mysql_backend()
    _ph = "%s" if _mysql else "?"
    _now_fn = "NOW()" if _mysql else "datetime('now')"
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        _has_updated_at = (prefer_updated_at
                           and "updated_at" in _ddl_safety.table_columns(c, "events"))
        _val_expr = (
            f"COALESCE(NULLIF(updated_at,''), NULLIF(created_at,''), {_now_fn})"
            if _has_updated_at else
            f"COALESCE(NULLIF(created_at,''), {_now_fn})")
        _status_ph = ",".join(_ph for _ in terminals)
        while True:
            c.execute(
                runtime_mig.events_pending_terminal_select(_status_ph, _TERMINAL_BACKFILL_BATCH),
                terminals)
            rows = c.fetchall()
            if not rows:
                break
            seqs = [r[0] for r in rows]
            c.execute(
                runtime_mig.events_backfill_completed_at_valued(
                    ",".join(_ph for _ in seqs), _status_ph, _val_expr),
                (*seqs, *terminals))
            conn.commit()
            if len(seqs) < _TERMINAL_BACKFILL_BATCH:
                break


def _fn_backfill_events_terminal_completed_at(conn=None) -> None:
    _backfill_events_terminal_completed_at(
        conn, terminals=_TERMINAL_EVENT_STATUSES_1105)


register_migration(
    version="202611060003",
    name="backfill_events_terminal_completed_at",
    kind="safe",
    fn=_fn_backfill_events_terminal_completed_at,
)


def _fn_backfill_events_terminal_completed_at_1497(conn=None) -> None:
    _backfill_events_terminal_completed_at(
        conn, terminals=_TERMINAL_EVENT_STATUSES, prefer_updated_at=True)


register_migration(
    version="202611080001",
    name="backfill_events_terminal_completed_at_1497",
    kind="safe",
    fn=_fn_backfill_events_terminal_completed_at_1497,
)


def _fn_backfill_events_terminal_completed_at_2233(conn=None) -> None:
    _backfill_events_terminal_completed_at(
        conn, terminals=_TERMINAL_EVENT_STATUSES, prefer_updated_at=True)


register_migration(
    version="202612240003",
    name="backfill_events_terminal_completed_at_2233",
    kind="safe",
    domains=("runtime",),
    fn=_fn_backfill_events_terminal_completed_at_2233,
)


def _fn_scene_pin_columns() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "devops_pipeline_scene", "is_pinned", "INTEGER NOT NULL DEFAULT 0", strict=True)
        _ensure_column(c, "devops_pipeline_scene", "pinned_at", "VARCHAR(32) DEFAULT NULL", strict=True)
        db.commit()


register_migration(
    version="202611100003",
    name="scene-pin-columns",
    kind="safe",
    fn=_fn_scene_pin_columns,
)



def _fn_takeover_client_session_v1() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "takeover_sessions", "client_session", "VARCHAR(128) NOT NULL DEFAULT ''")
        db.commit()


register_migration(
    version="202611170002",
    name="takeover-client-session-v1",
    kind="safe",
    fn=_fn_takeover_client_session_v1,
)


def _fn_takeover_finish_request_v1() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "takeover_sessions", "finish_requested_at", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(c, "takeover_sessions", "finish_files", "TEXT NOT NULL DEFAULT ''")
        db.commit()


def _fn_takeover_result_json_v1() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "takeover_sessions", "result_json", "TEXT NOT NULL DEFAULT ''")
        db.commit()


def _fn_takeover_host_os_v1() -> None:
    from src.kernel.session_manager import db
    c = db.cursor()
    for col, typ in (("host_os", "TEXT DEFAULT ''"), ("host_arch", "TEXT DEFAULT ''"),
                     ("host_shell", "TEXT DEFAULT ''")):
        try:
            c.execute(runtime_mig.takeover_sessions_add_column(col, typ))
        except Exception:
            pass
    try:
        db.commit()
    except Exception:
        pass


register_migration(
    version="202611170005",
    name="takeover-host-os-v1",
    kind="safe",
    fn=_fn_takeover_host_os_v1,
)


def _fn_takeover_sessions_user_id_uuid_v1() -> None:
    from src.kernel import db_registry
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "sqlite":
        return

    _ddl = ("ALTER TABLE takeover_sessions MODIFY COLUMN user_id "
            "VARCHAR(36) NOT NULL DEFAULT '0'")

    def _widen(cur) -> bool:
        cur.execute(
            "SELECT DATA_TYPE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='takeover_sessions' "
            "AND COLUMN_NAME='user_id'")
        row = cur.fetchone()
        dtype = str((row[0] if row else "") or "").lower()
        if dtype not in ("int", "bigint", "smallint", "tinyint", "mediumint"):
            return True
        return bool(_destructive_ddl(cur, _ddl, kind_hint="cleanup"))

    blocked = False
    with db_lock:
        c = db.cursor()
        try:
            if not _widen(c):
                blocked = True
        finally:
            db.commit()

    if db_registry.uses_own_dsn("runtime") and db_registry.current_domain() != "runtime":
        try:
            with db_registry.transaction("runtime") as rc:
                if not _widen(rc):
                    blocked = True
        except Exception as e:
            log.warning(f"takeover_sessions.user_id widen (runtime domain) failed: {e}")
            blocked = True

    if blocked:
        raise RuntimeError(
            "takeover_sessions.user_id 放宽被 min_code_version 门槛拦截或 runtime 域执行失败"
            "（本次不盖章，下次启动重试）")
    log.info("takeover_sessions.user_id widened to VARCHAR(36) (uuid) where applicable")


register_migration(
    version="202611200001",
    name="takeover-sessions-user-id-uuid-v1",
    kind="cleanup",
    fn=_fn_takeover_sessions_user_id_uuid_v1,
)


register_migration(
    version="202611170004",
    name="takeover-result-json-v1",
    kind="safe",
    fn=_fn_takeover_result_json_v1,
)


register_migration(
    version="202611170003",
    name="takeover-finish-request-v1",
    kind="safe",
    fn=_fn_takeover_finish_request_v1,
)


def _fn_takeover_schema_v1() -> None:
    with db_lock:
        c = db.cursor()
        c.execute(_TAKEOVER_SESSIONS_DDL)
        _ensure_column(c, "session_api_tokens", "kind", "VARCHAR(16) NOT NULL DEFAULT 'session'", strict=True)
        c.execute("UPDATE session_api_tokens SET kind='session' WHERE kind IN ('worker','takeover')")
        _ensure_column(c, "task_messages", "actor", "VARCHAR(128) NOT NULL DEFAULT 'agent'", strict=True)
        _ensure_column(c, "takeover_sessions", "token_issued_at", "INTEGER NOT NULL DEFAULT 0", strict=True)
        _ensure_column(c, "takeover_sessions", "handoff_seq", "INTEGER NOT NULL DEFAULT 0", strict=True)
        _ensure_column(c, "takeover_sessions", "next_agent", "VARCHAR(32) NOT NULL DEFAULT ''", strict=True)
        db.commit()

        _sat_key_col = "session_key(64)" if _mysql_backend() else "session_key"
        for ddl in (
            f"CREATE INDEX IF NOT EXISTS ix_sat_kind_key ON session_api_tokens(kind, {_sat_key_col})",
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_takeover_active ON takeover_sessions(active_key)",
            "CREATE INDEX IF NOT EXISTS ix_takeover_task ON takeover_sessions(task_id)",
            "CREATE INDEX IF NOT EXISTS ix_takeover_status ON takeover_sessions(status, updated_at)",
        ):
            try:
                c.execute(ddl)
            except Exception as e:
                msg = str(e).lower()
                if "already exists" not in msg and "duplicate" not in msg:
                    log.warning(f"takeover schema index skipped: {ddl} ({e})")
        db.commit()


register_migration(
    version="202611170001",
    name="takeover-sessions-v1",
    kind="safe",
    fn=_fn_takeover_schema_v1,
)

def _fn_repair_session_token_kind_v1() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "session_api_tokens", "kind",
                       "VARCHAR(16) NOT NULL DEFAULT 'worker'", strict=True)
        db.commit()
        _key_col = "session_key(64)" if _mysql_backend() else "session_key"
        try:
            c.execute(f"CREATE INDEX IF NOT EXISTS ix_sat_kind_key "
                      f"ON session_api_tokens(kind, {_key_col})")
        except Exception as e:
            _msg = str(e).lower()
            if "already exists" not in _msg and "duplicate" not in _msg:
                log.warning(f"repair ix_sat_kind_key skipped: {e}")
        db.commit()


register_migration(
    version="202611160006",
    name="repair-session-token-kind-v1",
    kind="safe",
    fn=_fn_repair_session_token_kind_v1,
)


def _fn_api_tokens_valid_until_v1() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "api_tokens", "valid_until", "VARCHAR(40) NULL", strict=False)
        db.commit()


register_migration(
    version="202612230002",
    name="api-tokens-valid-until-v1",
    kind="safe",
    fn=_fn_api_tokens_valid_until_v1,
)


def _fn_repair_task_messages_actor_v1() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "task_messages", "actor",
                       "VARCHAR(128) NOT NULL DEFAULT 'agent'", strict=True)
        db.commit()


register_migration(
    version="202611160007",
    name="repair-task-messages-actor-v1",
    kind="safe",
    fn=_fn_repair_task_messages_actor_v1,
)


def _fn_checksum(fn: Callable[[], None]) -> str:
    try:
        src = inspect.getsource(fn)
        return hashlib.sha256(src.encode("utf-8")).hexdigest()[:16]
    except Exception:
        pass
    try:
        import dis
        bytecode = dis.Bytecode(fn).dis()
        consts = repr(fn.__code__.co_consts)
        return hashlib.sha256((bytecode + consts).encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


_MdlWaitTimeout = _ddl_safety.MdlWaitTimeout
_is_mdl_timeout = _ddl_safety.is_mdl_timeout


def _query_mdl_holders(err: Exception) -> str:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, user, host, db, time, state "
                "FROM information_schema.processlist "
                "WHERE state LIKE '%metadata lock%' ORDER BY time DESC LIMIT 8")
            rows = c.fetchall() or []
        if not rows:
            return ""
        return "; ".join(
            "processlist_id=%s user=%s host=%s db=%s time=%ss state=%s" % r
            for r in rows)
    except Exception:
        return ""


def _get_meta_value_conn(conn, key: str) -> str:
    try:
        c = conn.cursor()
        c.execute(runtime_mig.SELECT_META__GET_META_VALUE_CONN, (key,))
        row = c.fetchone()
        return row[0] if row else ""
    except Exception:
        return ""


def _set_meta_value_conn(conn, key: str, value: str) -> None:
    try:
        c = conn.cursor()
        c.execute(runtime_mig.UPSERT_META__SET_META_VALUE_CONN, (key, value))
        conn.commit()
    except Exception as e:
        log.warning(f"_set_meta_value_conn failed: {key}: {e}")


def get_min_code_version() -> str:
    try:
        from src.domains.mgmt.user.db import get_meta_value
        return get_meta_value("min_code_version") or ""
    except Exception:
        return ""


def set_min_code_version(value: str) -> None:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("min_code_version", value)
    except Exception as e:
        log.warning(f"set_min_code_version failed: {e}")


def current_code_version() -> str:
    try:
        from src.api.code_version import current_code_version as _ccv
        return _ccv()
    except Exception:
        return ""


def _version_ge(self_ver: str, min_ver: str) -> bool:
    if not min_ver:
        return True
    if not self_ver:
        return False
    try:
        a = [int(p) for p in self_ver.replace("-", ".").split(".") if p.isdigit()]
        b = [int(p) for p in min_ver.replace("-", ".").split(".") if p.isdigit()]
        if a and b:
            return a >= b
    except Exception:
        pass
    return self_ver == min_ver


def _cleanup_gate_passed() -> bool:
    min_ver = get_min_code_version()
    if not min_ver:
        return True
    self_ver = current_code_version()
    ok = _version_ge(self_ver, min_ver)
    if not ok:
        log.info(f"cleanup gate: 自身版本 {self_ver} < meta.min_code_version {min_ver}"
                 f"（本实例为落后者，跳过 cleanup，下版本再试）")
    return ok


def _destructive_ddl(c, ddl: str, *, kind_hint: str = "cleanup",
                      version: str = "") -> bool:
    if kind_hint != "cleanup":
        raise ValueError(f"_destructive_ddl 仅接受 cleanup 语义，got kind_hint={kind_hint}")
    if _mysql_backend() and not _cleanup_gate_passed():
        log.info(f"_destructive_ddl 跳过（min_code_version 门槛未过）: {ddl}")
        _LEGACY_BLOCKED_DDL.append(ddl)
        return False
    try:
        c.execute(ddl)
    except Exception as e:
        if _is_mdl_timeout(e):
            _LEGACY_BLOCKED_DDL.append(f"{ddl}（MDL 超时）")
            raise _MdlWaitTimeout(str(e))
        _code = getattr(e, "args", (None,))[0] if getattr(e, "args", None) else None
        if isinstance(_code, int) and _code in (1050, 1051, 1054, 1060, 1061, 1091, 1146):
            log.debug(f"_destructive_ddl already in target state: {ddl}: {e}")
            return True
        log.warning(f"_destructive_ddl failed, not stamped: {ddl}: {e}")
        raise
    return True


from src.domains.mgmt.migrations.active_email_uniqueness import (
    ActiveEmailUniquenessMigration,
    ensure_active_email_index,
    migrate_active_email_uniqueness,
)

from src.domains.mgmt.migrations.verification_hash_width import (
    VerificationHashWidthMigration,
    migrate_verification_hash_width,
)
from src.domains.mgmt.migrations.scene_detect_jobs import (
    create_scene_detect_jobs_table as _fn_scene_detect_jobs,
)

register_migration(
    version="202611190102",
    name=VerificationHashWidthMigration.NAME,
    kind="safe",
    fn=migrate_verification_hash_width,
    domains=("mgmt",),
)

register_migration(
    version="202612060002",
    name="scene-custom-env-detect-jobs",
    kind="safe",
    fn=_fn_scene_detect_jobs,
    domains=("mgmt",),
)

from src.domains.mgmt.migrations.scene_detect_jobs_principal import (  # noqa: E402
    MIGRATION as _M_SCENE_DETECT_JOBS_PRINCIPAL,
)
register_migration(**_M_SCENE_DETECT_JOBS_PRINCIPAL)


register_migration(
    version="202611190101",
    name=ActiveEmailUniquenessMigration.NAME,
    kind="backfill",
    fn=migrate_active_email_uniqueness,
    domains=("mgmt",),
)


def _backfill_in_batches(c, sql_template: str, params: tuple = (),
                         batch_size: int = 1000, max_batches: int = 0) -> int:
    done = 0
    batches = 0
    while True:
        batches += 1
        if max_batches and batches > max_batches:
            break
        try:
            with db_lock:
                affected = c.execute(sql_template, (*params, batch_size))
                n = getattr(affected, "rowcount", 0) or 0
                db.commit()
            if not n:
                break
            done += n
            if n < batch_size:
                break
        except Exception as e:
            log.warning(f"_backfill_in_batches 第 {batches} 批失败（已完成 {done} 行），"
                        f"跳过剩余批次（下次续跑）: {e}")
            break
    return done


def _set_migration_session_lock_timeout(dconn, seconds: int = 10) -> None:
    try:
        cur = dconn.cursor()
        cur.execute(f"SET SESSION lock_wait_timeout = {int(seconds)}")
    except Exception as e:
        log.warning(f"SET SESSION lock_wait_timeout failed: {e}")


def _ensure_migration_session_lock_timeout(seconds: int = 10) -> None:
    if not _mysql_backend():
        return
    try:
        _set_migration_session_lock_timeout(db, seconds)
    except Exception as e:
        log.warning(f"SET SESSION lock_wait_timeout on migration session failed: {e}")


_MIGRATION_DOMAINS = ("mgmt", "runtime", "insight")


def _process_role() -> str:
    for key in ("GRAPE_PROCESS_ROLE", "GRAPE_SERVICE_NAME"):
        val = (os.environ.get(key) or "").strip().lower()
        if val:
            return val
    return ""


def _skip_db_init() -> bool:
    return (os.environ.get("GRAPE_SKIP_DB_INIT") or "").strip().lower() in (
        "1", "true", "yes", "on")


def current_migration_domain() -> str:
    if (os.environ.get("GRAPE_DOMAIN_LIB") or "").strip() not in ("1", "true", "yes"):
        return ""
    dom = (os.environ.get("GRAPE_MIGRATION_OWNER") or "").strip().lower()
    if dom in _MIGRATION_DOMAINS:
        return dom
    try:
        from src.kernel import db_registry as _dbreg

        inferred = (_dbreg.current_domain() or "").strip().lower()
        if inferred in _MIGRATION_DOMAINS:
            return inferred
    except Exception as e:
        log.debug(f"current_migration_domain: db_registry 推断失败: {e}")
    role = _process_role()
    if role in ("server", "mgmt", "main"):
        return "mgmt"
    if role == "event":
        return "runtime"
    if role == "insight":
        return "insight"
    return ""


def filter_migration_registry(registry: Optional[List[Migration]]) -> List["Migration"]:
    owner = current_migration_domain()
    if not owner:
        return list(registry or [])
    return [m for m in (registry or []) if _migration_domain_allows(m, owner)]


def _migration_domain_allows(m: "Migration", owner: str) -> bool:
    if not owner:
        return True
    return owner in (m.domains or ("mgmt",))


def _run_migrations_with_conn(conn, registry: Optional[List[Migration]] = None,
                              mdl_holders=None, allow_legacy: bool = True) -> None:
    if registry is None:
        registry = _MIGRATIONS
    _filtered = filter_migration_registry(registry)
    if len(_filtered) != len(registry):
        log.info(f"域迁移过滤（owner={current_migration_domain()}）："
                 f"{len(registry)} → {len(_filtered)} 条（域外条目由对应域进程负责）")
    registry = _filtered
    if mdl_holders is None:
        mdl_holders = _query_mdl_holders

    def _applied_versions() -> Optional[dict]:
        """台账现值。读失败返回 None，与「空台账」严格区分。

        以前这里 except 里直接 `return {}`，于是三种完全不同的状态被折叠成同一个
        「空台账」：表不存在（真的首次启动）、表在但没有行、以及**表在且有几百行、
        只是这次读不到**（连接被 wait_timeout 掐掉 / 锁等待超时 / 权限变更）。
        前两种走 legacy 首跑是对的；第三种会把这个存量库当成新库，把
        `_run_all_migrations()` 里 27 步手工迁移在线上重放一遍，并 UPSERT 一个
        `legacy-run-all-migrations` 章（`_LEGACY_STAMP_VERSION`），而启动日志里
        只有一行 warning。返回 None 让调用方拒绝在这种状态下做任何重放。
        """
        try:
            c = conn.cursor()
            c.execute(mgmt_mig.SELECT_GRAPE_T_SCHEMA_MIGRATIONS)
            return {r[0]: ((r[1] or ""), (r[2] or "")) for r in c.fetchall()}
        except Exception as _read_err:
            if not _ledger_table_maybe_exists():
                log.warning(f"grape_t_schema_migrations 尚不存在（首次启动），"
                            f"按空台账走 legacy 首跑: {_read_err}")
                return {}
            log.error(f"读取 grape_t_schema_migrations 失败（表存在，本次迁移段跳过、"
                      f"下次启动自动重试；不按空台账重放 legacy 全量）: {_read_err}")
            return None

    def _ledger_table_maybe_exists() -> bool:
        """台账表是否可能存在。探测本身失败时按「可能存在」保守处理。"""
        try:
            c = conn.cursor()
            return bool(_table_present(c, _LEDGER_TABLE))
        except Exception as _probe_err:
            log.warning(f"台账表存在性探测失败，按「可能存在」保守处理: {_probe_err}")
            return True

    applied = _applied_versions()
    if applied is None:
        log.error("迁移段跳过：台账可读性未知（表存在但读不到），拒绝在此状态下重跑 "
                  "legacy 全量；schema 保持现状，下次启动重试。")
        return

    if not applied and not allow_legacy:
        log.info(f"域库台账为空：只跑本域登记迁移（{len(registry)} 条），不跑 legacy 全量")
    if not applied and allow_legacy:
        _LEGACY_BLOCKED_DDL.clear()
        log.info("grape_t_schema_migrations 为空：按 legacy-stamp 首跑全量迁移"
                 "（行为与历史版本完全一致），完成后一次性盖帽收敛")
        try:
            _run_all_migrations()
        except _MdlWaitTimeout as _legacy_mdl:
            log.error(f"legacy 全量迁移 MDL 超时（{_legacy_mdl}），legacy-stamp 不打帽")
        if _LEGACY_BLOCKED_DDL:
            log.error(
                f"legacy-stamp 不打帽：{len(_LEGACY_BLOCKED_DDL)} 条 DDL 被拦截"
                f"（min_code_version 门槛未过 / MDL 超时），升级后下次启动自动重试。"
                f"清单: {_LEGACY_BLOCKED_DDL}")
            return
        try:
            c = conn.cursor()
            c.execute(
                mgmt_mig.UPSERT_GRAPE_T_SCHEMA_MIGRATIONS,
                (_LEGACY_STAMP_VERSION, _LEGACY_STAMP_NAME, "legacy-stamp",
                 _now_iso(), 0, ""))
            conn.commit()
            log.info(f"legacy-stamp 盖帽完成: version={_LEGACY_STAMP_VERSION}"
                     f"（此后启动只跑增量迁移）")
        except Exception as e:
            log.warning(f"legacy-stamp 盖章失败（下次启动重跑全量，幂等兜底）: {e}")
        applied = _applied_versions()

    _reconcile: List[Migration] = []
    for m in registry:
        if m.version not in applied:
            continue
        recorded_name = applied[m.version][0]
        if not (recorded_name and recorded_name != m.name):
            continue
        if getattr(m, "post_check", None) is None:
            log.error(
                f"迁移版本号撞号（同号不同名，非普通 checksum 漂移）: version={m.version} "
                f"库内盖章名={recorded_name} 本次注册名={m.name}。该号在目标库已被其它分支的"
                f"迁移占用，本次迁移会被判「已执行」而永久跳过、其 DDL 不会执行。"
                f"修复指引：把本次迁移 renumber 到未占用号（日期+序号顺延），并先核对目标库 "
                f"版本台账表 version/name 两列的现值。")
            continue
        try:
            m.post_check()
        except _NonOwnerObject as e:
            log.error(
                f"迁移撞号后置校验无法在本域执行: version={m.version} {m.name}: {e}；"
                f"不重跑（由 owner 域进程收敛）")
        except Exception as e:
            log.error(
                f"迁移版本号撞号且目标未到位（同号不同名）: version={m.version} "
                f"库内盖章名={recorded_name} 本次注册名={m.name}，后置校验失败: {e}。"
                f"将重跑幂等迁移并再次校验后再盖章（禁止静默跳过）。")
            _reconcile.append(m)
        else:
            log.warning(
                f"迁移版本号撞号（同号不同名）但目标已到位: version={m.version} "
                f"库内盖章名={recorded_name} 本次注册名={m.name}；按已执行处理，不重复执行。")

    for m in registry:
        if m.version in applied and m.fn is not None:
            recorded = applied[m.version][1]
            current = _fn_checksum(m.fn)
            if recorded and current and recorded != current:
                log.warning(
                    f"grape_t_schema_migrations checksum 漂移（只告警不阻断）: {m.version} {m.name}"
                    f" recorded={recorded} current={current}")

    pending = [m for m in registry if m.version not in applied]
    if _reconcile:
        _seen = {m.version for m in pending}
        pending.extend(m for m in _reconcile if m.version not in _seen)
        pending.sort(key=lambda m: m.version)
        log.error(f"grape_t_schema_migrations: {len(_reconcile)} 条撞号迁移目标未到位，"
                  f"纳入本次重跑（{', '.join(m.version + ' ' + m.name for m in _reconcile)}）")
    if not pending:
        log.info("grape_t_schema_migrations: 0 pending（全部已盖章，启动迁移段收敛）")
        return
    log.info(f"grape_t_schema_migrations: {len(pending)} pending / {len(registry)} registered")

    for mig in pending:
        started = _time_mod.monotonic()
        try:
            if mig.fn is not None:
                _ensure_migration_session_lock_timeout()
                mig.fn()
                try:
                    from src.domains.runtime.schema_probe import (
                        bump_schema_epoch, invalidate_schema_cache as _inv_schema)
                    _reason = f"migration:{mig.version}:{mig.name}"
                    bump_schema_epoch(conn, _reason)
                    _inv_schema(_reason)
                except Exception as _e:
                    log.warning(f"schema cache invalidation failed after migration "
                                f"{mig.version} {mig.name}: {_e}")
        except _MdlWaitTimeout as e:
            holders = mdl_holders(e)
            log.error(
                f"迁移 {mig.version} {mig.name} MDL 等待超时，跳过不盖章（下次续跑）: {e}"
                + (f"；MDL 持有者摘要: {holders}" if holders else ""))
            continue
        except _NonOwnerObject as e:
            log.info(f"迁移 {mig.version} {mig.name} 跳过不盖章（非 owner 视图，等 owner 库收敛）: {e}")
            continue
        except Exception as e:
            log.warning(f"迁移 {mig.version} {mig.name}（{mig.kind}）失败，跳过不盖章: {e}")
            continue
        if getattr(mig, "post_check", None) is not None:
            try:
                mig.post_check()
            except _NonOwnerObject as e:
                log.info(f"迁移 {mig.version} {mig.name} 后置校验非 owner 视图，跳过不盖章: {e}")
                continue
            except Exception as e:
                log.error(
                    f"迁移 {mig.version} {mig.name} 后置校验失败，不盖章（目标未到位，下次启动重试）: {e}")
                continue
        duration_ms = int((_time_mod.monotonic() - started) * 1000)
        try:
            c = conn.cursor()
            c.execute(
                mgmt_mig.UPSERT_GRAPE_T_SCHEMA_MIGRATIONS__RUN_MIGRATIONS_WITH_CONN,
                (mig.version, mig.name, mig.kind, _now_iso(), duration_ms,
                 _fn_checksum(mig.fn) if mig.fn else ""))
            conn.commit()
            log.info(f"迁移盖章: {mig.version} {mig.name}（{mig.kind}，{duration_ms}ms）")
        except Exception as e:
            log.warning(f"迁移 {mig.version} 盖章失败（fn 已执行，幂等兜底）: {e}")

    if _DDL_MANUAL_REVIEW:
        for entry in _DDL_MANUAL_REVIEW:
            log.error(f"[Issue #536 DDL 人工处理清单] {entry}")


def verify_migration_targets(conn=None, domain: Optional[str] = None,
                             raise_on_fail: bool = False) -> list:
    conn = db if conn is None else conn
    dom = (domain if domain is not None else current_migration_domain()) or ""
    failures: list = []
    try:
        cur = conn.cursor()
    except Exception as e:
        failures.append(f"后置校验无法取得游标: {e}")
        cur = None
    if cur is not None:
        if dom in ("", "mgmt"):
            try:
                from src.domains.mgmt.migrations.category_collapse_dict import (
                    verify_category_collapse,
                )
                verify_category_collapse(conn=conn)
            except Exception as e:
                failures.append(f"mgmt 分类字典后置校验失败: {e}")
            try:
                from src.domains.mgmt.migrations.org_repo_create_options import (
                    verify_org_repo_create_columns,
                )
                verify_org_repo_create_columns(conn=conn)
            except Exception as e:
                failures.append(f"mgmt organization 仓库创建选项列后置校验失败: {e}")
            try:
                from src.domains.mgmt.migrations.autopilot_dispatch_state import (
                    state_column_defaults_converged,
                )
                state_column_defaults_converged(conn=conn)
            except Exception as e:
                failures.append(f"mgmt autopilot 状态列默认值后置校验失败: {e}")
            try:
                from src.domains.mgmt.migrations.install_pool_text_defaults import (
                    verify_install_pool_text_defaults,
                )
                verify_install_pool_text_defaults(conn=conn)
            except Exception as e:
                failures.append(f"mgmt install-pool TEXT 默认值后置校验失败: {e}")
        if dom in ("", "runtime"):
            try:
                from src.domains.runtime.migrations.skill_detail_tables import (
                    verify_skill_classification_columns,
                )
                verify_skill_classification_columns(conn=conn)
            except Exception as e:
                failures.append(f"runtime skill 列后置校验失败: {e}")
        if dom in ("", "insight"):
            try:
                from src.domains.insight.observability.webhook_rejects import (
                    verify_time_index as verify_webhook_rejects_index,
                )
                verify_webhook_rejects_index()
            except Exception as e:
                failures.append(f"insight grape_t_obs_webhook_rejects 表/时间窗索引后置校验失败: {e}")
    if failures:
        msg = "迁移目标后置校验失败（台账与目标不一致，需按域重跑）: " + "; ".join(failures)
        log.error(msg)
        if raise_on_fail:
            raise RuntimeError(msg)
    else:
        log.info("迁移目标后置校验通过（分类一级集合 / skill 分类列 / organization 仓库列"
                 " / autopilot 状态列默认值 / grape_t_obs_webhook_rejects 时间窗索引）")
    return failures


def _now_iso() -> str:
    return _time_mod.strftime("%Y-%m-%d %H:%M:%S", _time_mod.localtime())


def _self_heal_system_llm_credentials_table(conn=None) -> None:
    try:
        from src.domains.mgmt.migrations.system_llm_credentials_table import (
            ensure_table as _ensure_system_llm_credentials_table,
        )
        _ensure_system_llm_credentials_table(conn=conn)
    except Exception as e:
        log.warning(f"schema self-heal (system llm credentials) failed: {e}")


def run_pending_migrations() -> None:
    _warn_missing_migration_owner_if_multi_db("pending")
    _ensure_migration_session_lock_timeout()
    try:
        _run_migrations_with_conn(db)
    except Exception as e:
        log.warning(f"run_pending_migrations 执行器异常，退回全量 _run_all_migrations: {e}")
        _run_all_migrations()
    _self_heal_system_llm_credentials_table()
    verify_migration_targets()
    try:
        _backfill_missing_migration_reports()
    except Exception as e:
        log.warning(f"Issue #1011 迁移报告补写异常（不阻断启动）: {e}")


def _ensure_migrations_ledger(conn) -> None:
    c = conn.cursor()
    c.execute(_SCHEMA_MIGRATIONS_DDL)
    conn.commit()


def _warn_missing_migration_owner_if_multi_db(call_site: str = "pending") -> None:
    try:
        from src.kernel import db_registry as _dbreg
        if not _dbreg.lib_enabled():
            return
    except Exception as _e:
        log.warning(f"迁移属主告警判定跳过（db_registry 不可用）: {_e}")
        return
    if (os.environ.get("GRAPE_MIGRATION_OWNER") or "").strip():
        return
    _resolved = current_migration_domain()
    if _resolved:
        log.info(f"[migration-guard] GRAPE_MIGRATION_OWNER 未显式设置，已按本进程推断域="
                 f"{_resolved}（库名/角色）；建议在启动脚本显式导出 —— "
                 f"mgmt=mgmt / event=runtime / insight=insight / worker 留空")
        return
    _roles = {
        (os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower(),
        (os.environ.get("GRAPE_SERVICE_NAME") or "").strip().lower(),
    }
    if "worker" in _roles:
        return
    if call_site == "domain":
        log.error(
            "[migration-guard] 多库 DSN（GRAPE_DSN_MGMT/RUNTIME/INSIGHT）已配置，"
            "但 GRAPE_MIGRATION_OWNER 为空：本进程未执行任何域迁移（域迁移入口直接跳过），"
            "登记的增量迁移将停留在未盖章状态。"
            "修复：启动脚本按角色导出 GRAPE_MIGRATION_OWNER —— mgmt=mgmt / event=runtime / "
            "insight=insight / worker 留空；参考 scripts/grape-systemd-run.sh 与 deploy/deploy3db.sh。"
        )
        return
    log.error(
        "[migration-guard] 多库 DSN（GRAPE_DSN_MGMT/RUNTIME/INSIGHT）已配置，"
        "但 GRAPE_MIGRATION_OWNER 为空：本进程将以「不筛域」形态执行全量迁移，"
        "可能把别域的表建进本域库（Issue #3527 空表遮蔽的成因）。"
        "修复：启动脚本按角色导出 GRAPE_MIGRATION_OWNER —— mgmt=mgmt / event=runtime / "
        "insight=insight / worker 留空；参考 scripts/grape-systemd-run.sh 与 deploy/deploy3db.sh。"
    )


def run_domain_migrations() -> None:
    if _skip_db_init():
        log.info("GRAPE_SKIP_DB_INIT 已置位：跳过域迁移（蓝实例不碰 schema，由正式实例收敛）")
        return
    _warn_missing_migration_owner_if_multi_db("domain")
    if _process_role() == "worker":
        log.info("run_domain_migrations: 进程角色=worker，与 event 共库，跳过域迁移")
        return
    domain = current_migration_domain()
    if domain not in ("runtime", "insight"):
        return
    registry = [m for m in _MIGRATIONS if domain in (m.domains or ())]
    if not registry:
        log.info(f"{domain} 域无登记的迁移，跳过")
        return
    try:
        _ensure_migrations_ledger(db)
    except Exception as e:
        log.warning(f"{domain} 域台账建立失败（不阻断启动）: {e}")
        return
    def _apply() -> None:
        _ensure_migration_session_lock_timeout()
        _run_migrations_with_conn(db, registry=registry, allow_legacy=False)
        verify_migration_targets(domain=domain)
        log.info(f"{domain} 域迁移完成（{len(registry)} 条登记）")

    try:
        _run_with_migrate_lock(_apply)
    except Exception as e:
        log.error(f"{domain} 域迁移执行器异常（不阻塞启动，下次重试）: {e}")


def _run_all_migrations():
    _tasks_to_issue_rename_pre_create()
    _create_tables()
    _seed_admin_accounts()
    _migrate_tables()
    _create_indexes()
    _seed_from_json()
    _seed_event_action_filter()
    _align_agent_enable()
    _cleanup_stale_meta()
    _cleanup_chat_shared_worker_runtime()
    _migrate_whitelist_from_file()
    _ensure_platform_storage_columns()
    _ensure_case_insensitive_indexes()
    _migrate_allow_signup_default()
    _cleanup_old_latency_logs()
    _init_scene_category_data()
    _init_scene_market_data()
    _init_scene_skill_ref()
    _init_skill_featured()
    _init_skill_category_data()
    _backfill_skill_category_id()
    try:
        _backfill_scene_display_names()
    except Exception as _e:
        log.warning(f"Scene display_name backfill failed: {_e}")
    try:
        _migrate_knowledge_dedup_and_ref()
    except Exception as _e:
        log.warning(f"Issue #67 knowledge migration failed: {_e}")
    try:
        _migrate_event_status_pending()
    except Exception as _e:
        log.warning(f"Event status-pending migration failed: {_e}")
    try:
        _cleanup_dup_chat_config_rows()
    except Exception as _e:
        log.warning(f"Chat config dedup migration failed: {_e}")
    try:
        _migrate_a2a_idempotency_key()
    except Exception as _e:
        log.warning(f"A2A idempotency key migration failed: {_e}")
    try:
        _migrate_issue_created_by()
    except Exception as _e:
        log.warning(f"Issue #805 issue created_by migration failed: {_e}")
    try:
        from src.domains.runtime.schema_probe import (
            bump_schema_epoch, invalidate_schema_cache as _inv_schema)
        bump_schema_epoch(db, "db_setup._run_all_migrations")
        _inv_schema("db_setup._run_all_migrations")
    except Exception as _e:
        log.warning(f"schema cache invalidation failed after _run_all_migrations: {_e}")


def _migrate_issue_vcs_exists():
    from src.kernel.session_manager import db as _db, db_lock
    wanted = {"vcs_exists", "vcs_checked_at"}
    conn = _migration_conn("runtime", default=_db)
    with (db_lock if conn is _db else nullcontext()):
        c = conn.cursor()
        _ensure_column(c, "issue", "vcs_exists", "INTEGER NOT NULL DEFAULT 1",
                       strict=True, force=True)
        _ensure_column(c, "issue", "vcs_checked_at", "TEXT DEFAULT NULL",
                       allow_copy=True, strict=True, force=True)
        conn.commit()
        cols = {r[1] for r in c.execute("PRAGMA table_info(issue)").fetchall()}
        missing = wanted - cols
        if missing:
            raise RuntimeError(
                f"issue.vcs_exists migration finished but columns still missing: {sorted(missing)}")


register_migration(
    "202611060004", "issue995_issue_vcs_exists_columns", "safe",
    _migrate_issue_vcs_exists)


def _fn_normalize_legacy_health_column(conn=None) -> int:
    _own = conn is None
    if _own:
        conn = db
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        is_mysql = False
    from src.domains.runtime.engine.health import derive_runtime_health
    import time as _time

    def _has_col() -> bool:
        if is_mysql:
            c.execute(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='agent_runtimes' "
                "AND COLUMN_NAME='health'")
            return bool(c.fetchone()[0])
        try:
            return any(r[1] == "health" for r in c.execute(
                "PRAGMA table_info(agent_runtimes)").fetchall())
        except Exception:
            return False

    changed = 0
    with db_lock:
        c = conn.cursor()
        if not _has_col():
            return 0
        _ph = "%s" if is_mysql else "?"
        c.execute(runtime_mig.AGENT_RUNTIMES_HEALTH_ROWS)
        rows = c.fetchall()
        now_ts = _time.time()
        from src.domains.runtime.engine.health import derive_local_runtime_health
        for rid, status, last_seen, health, cred, installed, healthy in rows:
            if not (cred or 0):
                target = derive_local_runtime_health(
                    bool(installed if installed is not None else 1), bool(healthy))
            else:
                target = derive_runtime_health(status or "offline", last_seen, now_ts)
            if (health or "") == target:
                continue
            c.execute(runtime_mig.agent_runtimes_set_health(_ph), (target, rid, health))
            changed += c.rowcount if c.rowcount and c.rowcount > 0 else 0
        conn.commit()
    if changed:
        log.info(f"Issue #1496: 遗留 health 列回填 {changed} 行（按 status+last_seen 派生口径）")
    return changed


register_migration(
    "202611080002", "issue1496_normalize_legacy_health_column", "safe",
    _fn_normalize_legacy_health_column)


def _fn_normalize_task_messages_created_at_default(conn=None) -> int:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        if not _is_mysql_backend():
            return 0
    except Exception:
        return 0
    _own = conn is None
    if _own:
        conn = db
    try:
        with db_lock:
            c = conn.cursor()
            c.execute(
                "SELECT COLUMN_DEFAULT FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='task_messages' "
                "AND COLUMN_NAME='created_at'")
            row = c.fetchone()
            if not row:
                return 0
            _cur_default = str(row[0] or "")
            if "+00:00" in _cur_default:
                return 0
            c.execute(
                runtime_mig.ALTER_TASK_MESSAGES)
            conn.commit()
            log.info("Issue #1495: task_messages.created_at 默认值改为 ISO+00:00（UTC）")
            return 1
    except Exception as e:
        log.warning(f"Issue #1495 default migration skipped: {e}")
        try:
            conn.rollback()
        except Exception:
            pass
        return 0


register_migration(
    "202611080003", "issue1495_task_messages_created_at_default", "safe",
    _fn_normalize_task_messages_created_at_default)


def _migrate_issue_created_by():
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "issue", "created_by", "TEXT DEFAULT ''")
            db.commit()
    except Exception as e:
        log.warning(f"issue created_by column migration failed: {e}")


def _migrate_a2a_idempotency_key():
    from src.kernel.session_manager import db, db_lock
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "events", "idempotency_key", "TEXT DEFAULT NULL")
        db.commit()
        if is_mysql:
            try:
                c.execute(
                    "SELECT COUNT(*) FROM information_schema.statistics"
                    " WHERE table_schema = DATABASE()"
                    " AND table_name = 'events' AND index_name = 'idx_events_idem'")
                if (c.fetchone()[0] or 0) == 0:
                    c.execute("CREATE UNIQUE INDEX idx_events_idem ON events(repo_key, idempotency_key)")
                    db.commit()
            except Exception as e:
                log.warning(f"events idempotency index (mysql) failed: {e}")
        else:
            try:
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_events_idem"
                          " ON events(repo_key, idempotency_key)")
                db.commit()
            except Exception as e:
                log.warning(f"events idempotency index (sqlite) failed: {e}")


def _migrate_release_subissue_unique_index():
    from src.kernel.session_manager import db, db_lock
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass
    with db_lock:
        c = db.cursor()
        for _col, _ddl in (
            ("release_candidate_sha", "TEXT DEFAULT ''"),
            ("release_target_env", "TEXT DEFAULT ''"),
            ("release_evidence_ref", "TEXT DEFAULT ''"),
            ("release_approved_by", "VARCHAR(36) DEFAULT ''"),
            ("release_approved_at", "TEXT DEFAULT ''"),
            ("release_result", "TEXT DEFAULT ''"),
            ("release_failure_reason", "TEXT DEFAULT ''"),
        ):
            _ensure_column(c, "issue", _col, _ddl, allow_copy=True)
        db.commit()
        if is_mysql:
            try:
                c.execute(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='issue' "
                    "AND COLUMN_NAME='release_bind_env'")
                if (c.fetchone()[0] or 0) == 0:
                    c.execute(
                        runtime_mig.ALTER_ISSUE)
                    db.commit()
                c.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_issue_release_bind ON issue"
                    "(repo_key, parent_issue_number, release_candidate_sha, release_bind_env)")
                db.commit()
            except Exception as e:
                log.warning(f"release subissue unique index (mysql) failed: {e}")
        else:
            try:
                c.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_release_subissue ON issue"
                    "(repo_key, parent_issue_number, release_candidate_sha, release_target_env) "
                    "WHERE release_target_env != ''")
                db.commit()
            except Exception as e:
                log.warning(f"release subissue unique index (sqlite) failed: {e}")


def _mig_issue627_drop_legacy_production_release():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.execute("DROP TABLE IF EXISTS production_release")
        db.commit()
    log.info("Dropped legacy production_release table (Issue #627 Plan C)")


register_migration(
    "202611020003", "issue627_release_subissue_unique_index", "safe",
    _migrate_release_subissue_unique_index)
register_migration(
    "202611020004", "issue627_drop_legacy_production_release", "cleanup",
    _mig_issue627_drop_legacy_production_release)


def _fn_add_agent_runtimes_probe_spawn_fail_count() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "agent_runtimes", "probe_spawn_fail_count", "INT DEFAULT 0")
        db.commit()


register_migration(
    version="202611150008",
    name="add-agent-runtimes-probe-spawn-fail-count",
    kind="safe",
    fn=_fn_add_agent_runtimes_probe_spawn_fail_count,
)


def _fn_issue2133_engine_recovery_schema() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "agent_runtimes", "spawn_fail_since", "TEXT DEFAULT ''")
        _ensure_column(c, "agent_runtimes", "spawn_fail_warned_at", "TEXT DEFAULT ''")
        _ensure_column(c, "agent_runtimes", "spawn_fail_degraded_at", "TEXT DEFAULT ''")
        _ensure_column(c, "agent_runtimes", "probe_ok_streak", "INT DEFAULT 0")
        db.execute(_ENGINE_LIFECYCLE_AUDIT_DDL)
        db.commit()


register_migration(
    version="202611150007",
    name="issue2133-engine-recovery-schema",
    kind="safe",
    fn=_fn_issue2133_engine_recovery_schema,
)


def _mig_issue3349_issue_repo_title_index() -> None:
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass
    _idx = "idx_issue_repo_title"
    with db_lock:
        c = db.cursor()
        try:
            if is_mysql:
                c.execute(
                    "SELECT COUNT(*) FROM information_schema.statistics "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='issue' "
                    "AND INDEX_NAME=%s", (_idx,))
                if c.fetchone()[0]:
                    return
                c.execute(f"CREATE INDEX {_idx} ON issue (repo_key(64), title(191))")
            else:
                c.execute("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (_idx,))
                if c.fetchone():
                    return
                c.execute(f"CREATE INDEX {_idx} ON issue (repo_key, title)")
            db.commit()
            log.info(f"Issue #3349: created index {_idx} on issue")
        except Exception as e:
            log.warning(f"Issue #3349 issue(repo_key,title) index failed (dedupe degrades to repo scan): {e}")


register_migration(
    "202611260015", "issue3349_issue_repo_title_index", "safe",
    _mig_issue3349_issue_repo_title_index,
    domains=("runtime",))


def _ensure_case_insensitive_indexes():
    from src.kernel.session_manager import db, db_lock
    is_mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception:
        pass

    if not is_mysql:
        _sqlite_indexes = [
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_grape_accounts_username_lower ON grape_accounts(LOWER(username))",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_admin_accounts_username_lower ON admin_accounts(LOWER(username))",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_login_whitelist_gitcode_lower ON login_whitelist(LOWER(gitcode_username)) WHERE gitcode_username IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_login_whitelist_github_lower ON login_whitelist(LOWER(github_username)) WHERE github_username != ''",
        ]
        for sql in _sqlite_indexes:
            try:
                with db_lock:
                    db.execute(sql)
                    db.commit()
            except Exception as e:
                log.warning(f"_ensure_case_insensitive_indexes (SQLite): {e}")
        return

    _mysql_targets = [
        ("grape_accounts", "username", "username_lower", "LOWER(username)"),
        ("admin_accounts", "username", "username_lower", "LOWER(username)"),
        ("login_whitelist", "gitcode_username", "gitcode_username_lower", "LOWER(gitcode_username)"),
        ("login_whitelist", "github_username", "github_username_lower", "LOWER(NULLIF(github_username, ''))"),
    ]
    for table, col, gen_col, gen_expr in _mysql_targets:
        idx_name = f"uq_{table}_{gen_col}"
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                    (table, gen_col),
                )
                if c.fetchone()[0] == 0:
                    c.execute(
                        f"ALTER TABLE {table} ADD COLUMN {gen_col} VARCHAR(128) AS ({gen_expr}) STORED"
                    )
                    db.commit()
                    log.info(f"Added generated column {table}.{gen_col}")
                c.execute(
                    "SELECT COUNT(*) FROM information_schema.statistics "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s",
                    (table, idx_name),
                )
                if c.fetchone()[0] == 0:
                    c.execute(f"CREATE UNIQUE INDEX {idx_name} ON {table}({gen_col})")
                    db.commit()
                    log.info(f"Created case-insensitive index {idx_name}")
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            log.warning(f"_ensure_case_insensitive_indexes: {table}.{col} failed: {e}")


def _migrate_allow_signup_default():
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        existing = get_meta_value("allow_signup")
        if existing:
            return
        with db_lock:
            c = db.cursor()
            c.execute(mgmt_mig.SELECT_GRAPE_ACCOUNTS)
            user_count = c.fetchone()[0]
        if user_count > 0:
            set_meta_value("allow_signup", "1")
            log.info("_migrate_allow_signup_default: upgrade detected (grape_accounts not empty), set allow_signup=1 for backward compat")
    except Exception as e:
        log.warning(f"_migrate_allow_signup_default failed: {e}")


def _run_with_migrate_lock(runner) -> None:
    from src.kernel.mysql_compat import get_db_backend
    if get_db_backend() != "mysql":
        runner()
        return

    try:
        from src.kernel.mysql_compat import mysql_config
        _lock_name = "grape_migrate_" + (mysql_config().get("database") or "default")
    except Exception:
        _lock_name = "grape_migrate"

    _factory = getattr(db, "dedicated_connection", None)
    if _factory is None:
        log.error("migrate lock UNAVAILABLE (db 后端为 mysql 但无 dedicated_connection 支持)；"
                  "锁状态不确定，拒绝无锁执行迁移")
        raise RuntimeError("migrate lock unavailable: dedicated_connection missing")
    try:
        _dconn = _factory()
    except Exception as _lock_err:
        log.error(f"migrate lock UNAVAILABLE (dedicated conn failed: {_lock_err})；"
                  f"锁状态不确定，拒绝无锁执行迁移")
        raise RuntimeError(f"migrate lock unavailable: dedicated conn failed: {_lock_err}")

    try:
        _acquired = False
        try:
            _acquired, _waited = _acquire_migrate_lock(_dconn, _lock_name)
        except Exception as _ae:
            log.error(f"migrate lock acquire failed: {_ae}；锁状态不确定，拒绝执行迁移")
            raise RuntimeError(f"migrate lock acquire failed: {_ae}")
        if not _acquired:
            _holder = _query_lock_holder_info(_dconn, _lock_name)
            log.error(f"migrate lock NOT acquired: {_lock_name}，拒绝执行迁移"
                      + (f"；holder: {_holder}" if _holder else "（无持锁者信息）"))
            raise RuntimeError(f"migrate lock not acquired: {_lock_name}")
        _set_migration_session_lock_timeout(_dconn, 10)
        try:
            with db_lock:
                runner()
        finally:
            if _acquired:
                try:
                    _cur = _dconn.cursor()
                    _cur.execute("SELECT RELEASE_LOCK(%s)", (_lock_name,))
                    _r = _cur.fetchone()
                    log.info(f"migrate lock released: {_lock_name}"
                             f"（RELEASE_LOCK={_r[0] if _r else None}）")
                except Exception as _re:
                    log.warning(f"migrate lock release failed（连接 close 会兜底释放）: {_re}")
    finally:
        _dconn.close()


_SHADOW_KNOWN_RUNTIME_TABLES = (
    "runtime_credentials",
    "grape_t_runtime_credential_repos",
    "agent_runtimes",
    "agent_tasks",
    "task_messages",
    "events",
    "issue",
)


def _foreign_table_shadows(conn=None) -> list[dict]:
    if not _mysql_backend():
        return []
    _conn = conn if conn is not None else db
    try:
        from src.kernel import table_ownership as _own
        row = _conn.execute("SELECT DATABASE()").fetchone()
        dbname = str((row[0] if row else "") or "")
        dom = _own._domain_from(dbname)
        if not dom:
            return []
        return _own.audit_foreign_copies(_conn, dbname, count_rows=False)
    except Exception as e:
        log.warning(f"[TABLE_SHADOW_GUARD] 自检失败（不等于干净）: {e}")
        return []


def _check_foreign_table_shadowing() -> list[str]:
    items = _foreign_table_shadows()
    if not items:
        return []
    names = [i["table"] for i in items]
    _known = sorted(set(names) & set(_SHADOW_KNOWN_RUNTIME_TABLES))
    _shown = ", ".join(f"{i['table']}(owner={i['owner']})" for i in items[:12])
    if len(items) > 12:
        _shown += f" ... 共 {len(items)} 张"
    log.error(
        f"[TABLE_SHADOW_GUARD] 本库存在 {len(items)} 张别域 BASE TABLE 影子表 "
        f"(已知 runtime 表命中 {len(_known)} 张: {', '.join(_known) or '-'}): {_shown}。"
        f"裸 SQL 读影子表会成功返回空/旧数据且不报错；禁止自动删（非空副本可能是真源）。"
        f"清理：确认 0 行后可设 GRAPE_TABLE_COPY_CLEANUP=1 走迁移 202611210005，"
        f"非空副本需人工裁决后 DROP。")
    return names


def init_database():
    if _skip_db_init():
        log.info("GRAPE_SKIP_DB_INIT 已置位：跳过 schema 初始化/迁移（执行侧 agent 不需要建表）")
        return

    try:
        from src.api import contracts_wiring
        contracts_wiring.bind_all(replace=True)
    except Exception as _cw:
        log.warning("kernel 端口绑定失败（kernel 侧 port 调用将 fail-fast）: %s", _cw)
    try:
        from src.kernel.session_manager import prune_db_backups, _db_path
        prune_db_backups(_db_path)
    except Exception as _pb:
        log.warning(f"DB backup prune skipped: {_pb}")

    _run_with_migrate_lock(run_pending_migrations)
    _ensure_platform_storage_columns()
    _check_identity_relations()
    _finalize_index_failures()
    _check_index_creation()
    _check_foreign_table_shadowing()
    _check_distributed_locks()


_IDENTITY_RELATIONS = ("external_identities", "grape_accounts")
_IDENTITY_RELATION_REMEDIATION = (
    "python3 scripts/domain_view_freshness.py --repair "
    "（owner=mgmt 补建跨域视图；存量 mgmt 库缺基表时由迁移 202611230013 补建）")
_IDENTITY_DOMAIN = "mgmt"
_IDENTITY_DOMAIN_REMEDIATION = (
    "worker/event 进程需可见 GRAPE_DSN_MGMT（三库拓扑下不共享该 DSN 时请用 "
    "GRAPE_3DB_ENV drop-in 统一下发）；缺 DSN 时 mgmt 域不可用，身份解析会降级为 []"
    "（等同「无身份」，用户绑定/PAT 回填全部失效）")


def _check_identity_domain() -> str:
    try:
        from src.kernel.db_registry import route_of
        return route_of(_IDENTITY_DOMAIN)
    except Exception as _e:
        log.error(
            "schema self-check: identity domain '%s' unavailable (%s): starts degraded, "
            "identity lookups return []; remediation: %s",
            _IDENTITY_DOMAIN, _e, _IDENTITY_DOMAIN_REMEDIATION)
        return ""


def _sqlite_schema_prefixed() -> bool:
    try:
        from src.kernel.db import get_db_backend, schema_mode_enabled
        return get_db_backend() != "mysql" and schema_mode_enabled()
    except Exception:
        return False


def _identity_physical_name(table: str) -> str:
    from src.kernel.db import t_mgmt
    return t_mgmt(table)


def _check_identity_relations(relation_kind=None) -> list[str]:
    from src.domains.runtime.schema_probe import relation_kind as _default_probe

    probe = relation_kind or _default_probe
    missing: list[str] = []
    _domain_route = _check_identity_domain()
    try:
        from src.kernel.db_registry import current_domain, database_of
        _db_label = database_of(current_domain() or "") or os.environ.get("DEVOPS_DB_NAME", "")
    except Exception:
        _db_label = ""
    try:
        with db_lock:
            c = db.cursor()
            _prefix_probe = _sqlite_schema_prefixed()
            for _table in _IDENTITY_RELATIONS:
                _probe = _identity_physical_name(_table) if _prefix_probe else _table
                if probe(c, _probe) is None:
                    missing.append(_table)
    except Exception as _e:
        log.warning(f"schema self-check (identity relations) skipped: {_e}")
        return []
    if missing:
        log.error(
            "schema self-check: identity relation(s) missing in db=%s (domain=%s route=%s): %s "
            "(身份解析将 1146/降级); remediation: %s",
            _db_label or "current", _IDENTITY_DOMAIN, _domain_route or "unavailable",
            ",".join(missing), _IDENTITY_RELATION_REMEDIATION)
    else:
        log.info("schema self-check: identity relations present in db=%s (domain=%s route=%s) (%s)",
                 _db_label or "current", _IDENTITY_DOMAIN, _domain_route or "unavailable",
                 ",".join(_IDENTITY_RELATIONS))
    return missing


def _check_index_creation() -> list[str]:
    failed = index_create_failures()
    if failed:
        log.error(
            "schema self-check: %d startup index(es) failed to create: %s; "
            "remediation: 按同进程 'Create index failed' 日志定位 SQL 并手工重建缺失索引",
            len(failed), ",".join(failed))
    return failed
_SCHEMA_CONTRACTS = (
    {"table": "grape_t_plugin_registry", "columns": ("scope", "owner_id"),
     "migration": "202612040006", "via": "main"},
    {"table": "grape_t_repo_credentials", "columns": ("id", "repo_key", "cred_type", "value"),
     "migration": "202611220001", "via": "insight"},
)
_SCHEMA_SELFCHECK_REMEDIATION = (
    "owner 库执行对应迁移/建表后，跑 python3 scripts/domain_view_freshness.py "
    "--repair 重建非 owner 库跨域视图（scripts/view_create_missing_allowlist.txt "
    "已登记），再重启进程；rc 回填走 scripts/backfill_repo_bot_credentials.py")


def _schema_selfcheck_strict() -> bool:
    """``GRAPE_SCHEMA_SELFCHECK_STRICT=1`` → 缺契约 fail-fast（默认只 ERROR 不阻断）。"""
    return (os.environ.get("GRAPE_SCHEMA_SELFCHECK_STRICT") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _check_schema_contracts(column_exists=None, relation_kind=None) -> list:
    """启动期自检：当前读路径上的契约列是否在位（返回缺失清单，探测异常不抛）。

    每契约一条 ERROR（表名/列名/期望迁移版本/修复命令）；strict 模式抛错 fail-fast。
    探测自身异常只 WARN（不伪装成缺列——#3897 同口径，方言/权限差异不得误报）。
    """
    from src.domains.runtime.schema_probe import column_exists as _default_col
    from src.domains.runtime.schema_probe import relation_kind as _default_rel

    probe_col = column_exists or _default_col
    probe_rel = relation_kind or _default_rel
    missing: list[str] = []
    for contract in _SCHEMA_CONTRACTS:
        table = contract["table"]
        try:
            if contract["via"] == "insight":
                from src.kernel import db_registry

                with db_registry.cursor_for("insight") as c:
                    _missing = _contract_columns_missing(c, contract, probe_col, probe_rel)
            else:
                with db_lock:
                    c = db.cursor()
                    _missing = _contract_columns_missing(c, contract, probe_col, probe_rel)
        except Exception as _e:
            log.warning(f"schema self-check (contracts) skipped for {table}: {_e}")
            continue
        missing.extend(_missing)
        if _missing:
            log.error(
                "schema self-check: contract drift — %s 缺列 %s（期望迁移 %s，探测路由 "
                "%s）；该表读路径将降级/停用；remediation: %s",
                table, ",".join(_missing), contract["migration"], contract["via"],
                _SCHEMA_SELFCHECK_REMEDIATION)
    if missing and _schema_selfcheck_strict():
        raise RuntimeError(
            f"schema self-check failed (GRAPE_SCHEMA_SELFCHECK_STRICT): {missing}")
    if not missing:
        log.info("schema self-check: contracts present (%s)",
                 ",".join(c["table"] for c in _SCHEMA_CONTRACTS))
    return missing


def _contract_columns_missing(c, contract, probe_col, probe_rel) -> list:
    """单契约探测：关系在位与否 + 契约列逐一探测（返回缺失描述清单）。"""
    table = contract["table"]
    out: list[str] = []
    if probe_rel(c, table) is None:
        return [f"{table}(relation)"]
    for col in contract["columns"]:
        if not probe_col(c, table, col):
            out.append(f"{table}.{col}")
    return out

_DISTRIBUTED_LOCKS_REMEDIATION = (
    "在 worker/主控进程执行启动迁移 "
    "python3 -c \"from src.api.db_setup import init_database; init_database()\" "
    "（迁移 202612250003 幂等补建），或重装/升级 worker 发行包使启动迁移自动执行")


def _check_distributed_locks(present=None) -> list[str]:
    try:
        if present is None:
            from src.domains.runtime.schema_probe import distributed_locks_present as present
        result = present()
    except Exception as _e:
        log.warning(f"schema self-check (distributed_locks) skipped: {_e}")
        return []
    if result is None:
        log.warning("schema self-check: distributed_locks presence unknown "
                    "（runtime 域不可路由或探测失败）")
        return []
    if not result:
        log.error("schema self-check: distributed_locks missing in runtime db "
                  "（分支守卫租约将 fail-closed 阻断 push）; remediation: %s",
                  _DISTRIBUTED_LOCKS_REMEDIATION)
        return ["distributed_locks"]
    log.info("schema self-check: distributed_locks present in runtime db")
    return []


def _migrate_event_status_pending():
    try:
        from src.kernel.mysql_compat import get_db_backend
        with db_lock:
            c = db.cursor()
            c.execute(
                runtime_mig.UPDATE_EVENTS)
            _n1 = c.rowcount
            c.execute(
                runtime_mig.UPDATE_EVENTS__MIGRATE_EVENT_STATUS_PENDING)
            _n2 = c.rowcount
            db.commit()
        if _n1 or _n2:
            log.info(f"Event status-pending migration: {_n1} running+queued -> pending, "
                     f"{_n2} running+untasked -> pending")
    except Exception as e:
        log.warning(f"Event status-pending migration failed: {e}")


def _cleanup_dup_chat_config_rows():
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                runtime_mig.DELETE_CHAT_AGENT_SESSION)
            _n = c.rowcount
            db.commit()
        if _n:
            log.info(f"Chat config dedup migration: removed {_n} duplicate repo_key='' row(s)")
    except Exception as e:
        log.warning(f"Cleanup dup chat config rows failed: {e}")


def _migrate_knowledge_dedup_and_ref():
    from src.kernel.mysql_compat import get_db_backend
    _is_mysql = get_db_backend() == "mysql"

    _issue95_done = False
    with db_lock:
        try:
            row = db.cursor().execute(
                runtime_mig.SELECT_META__MIGRATE_KNOWLEDGE_DEDUP_AND
            ).fetchone()
            _issue95_done = bool(row and row[0] == '1')
        except Exception:
            pass

    with db_lock:
        c = db.cursor()

        c.execute(
            mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE)
        c.execute(
            mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND)
        c.execute(
            mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND_2)

        from src.domains.mgmt.knowledge import derive_knowledge_name, derive_knowledge_description
        from src.kernel.repo_key import (BASELINE_NAME_MAP, BASELINE_DESC_MAP,
                                  BASELINE_NAME_FALLBACK, BASELINE_DESC_FALLBACK)
        _UNIFIED_DESC = "codegraph 自动生成的项目基线知识"
        _rows = c.execute(
            mgmt_mig.SELECT_AGENT_SHARED_KNOWLEDGE,
            (BASELINE_NAME_FALLBACK, _UNIFIED_DESC)
        ).fetchall()
        _updates = []
        for _rid, _scope, _source, _agent_type, _issue_num, _cur_name, _fp, _obs, _cur_desc in _rows:
            if _source == "manual":
                if not _cur_name:
                    _new_name = derive_knowledge_name(_scope, _agent_type or "", _issue_num or 0, _fp or _obs or "")
                    _updates.append((_new_name, _cur_desc or "", _rid))
                continue
            _new_name = derive_knowledge_name(_scope, _agent_type or "", _issue_num or 0, _fp or _obs or "")
            _needs_name = (_cur_name != _new_name)
            _new_desc = derive_knowledge_description(_scope, _agent_type or "", _issue_num or 0, _fp or _obs or "")
            _needs_desc = (not _cur_desc or _cur_desc == _UNIFIED_DESC) and bool(_new_desc)
            _final_desc = _new_desc if _needs_desc else (_cur_desc or "")
            if _needs_name or _needs_desc:
                _updates.append((_new_name, _final_desc, _rid))
        if _updates:
            c.executemany(
                mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND_3,
                _updates)
            log.info(f"[issue67] backfilled name/description for {len(_updates)} rows")

        c.execute(
            mgmt_mig.DELETE_SCENE_KNOWLEDGE_REF)
        c.execute(
            mgmt_mig.DELETE_AGENT_SHARED_KNOWLEDGE)
        c.execute(
            mgmt_mig.DELETE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND)
        c.execute(
            mgmt_mig.DELETE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND)

        _ensure_column(c, "scene_knowledge_ref", "issue_num", "INTEGER NOT NULL DEFAULT 0")

        _ensure_column(c, "scene_market", "preset_custom_fields", "TEXT DEFAULT '[]'")

        _ensure_column(c, "agent_runtimes", "detached_from_scenes_at", "TEXT DEFAULT ''")

        if _is_mysql:
            try:
                c.execute("DROP INDEX knowledge_id ON scene_knowledge_ref")
            except Exception:
                pass
            try:
                c.execute(
                    "CREATE UNIQUE INDEX uk_kid_scene_agent_issue "
                    "ON scene_knowledge_ref (knowledge_id, scene_id, agent_type, issue_num)")
            except Exception:
                pass

        c.execute(
            mgmt_mig.INSERT_IGNORE_SCENE_KNOWLEDGE_REF)
        c.execute(
            mgmt_mig.INSERT_IGNORE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND)
        c.execute(
            mgmt_mig.INSERT_IGNORE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND_2)
        c.execute(
            mgmt_mig.INSERT_IGNORE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND_3)

        if not _issue95_done:
            try:
                c.execute(
                    mgmt_mig.DELETE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND_2)
            except Exception:
                pass

            try:
                c.execute(
                    mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND_4)
            except Exception:
                pass

            try:
                c.execute(
                    runtime_mig.UPSERT_META__MIGRATE_KNOWLEDGE_DEDUP_AND)
            except Exception:
                pass

        try:
            from src.domains.runtime.storage import get_storage
            _storage = get_storage()
            if _storage is not None:
                import hashlib as _hashlib
                _prefix = os.environ.get("OBS_PREFIX", "") or ""
                _empty_hash_rows = c.execute(
                    mgmt_mig.SELECT_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND
                ).fetchall()
                for _kid, _obs_key in _empty_hash_rows:
                    for _try_key in (_obs_key, f"{_prefix}/{_obs_key}"):
                        _data = _storage.read_bytes(_try_key)
                        if _data:
                            _h = _hashlib.sha256(_data).hexdigest()
                            c.execute(mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND_5, (_h, _kid))
                            break
        except Exception as _e:
            log.warning(f"[migrate] content_hash backfill failed: {_e}")

        try:
            _has_orphan = c.execute(
                mgmt_mig.SELECT_SCENE_KNOWLEDGE_REF
            ).fetchone()[0]
            if _has_orphan:
                c.execute(
                    mgmt_mig.DELETE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND_3)
                log.info("[issue67] cleaned orphan scene_knowledge_ref")
        except Exception as _e:
            log.warning(f"[issue67] orphan ref cleanup failed: {_e}")

        db.commit()

    if _is_mysql:
        try:
            from src.kernel.mysql_compat import mysql_config
            import pymysql
            cfg = mysql_config()
            conn = pymysql.connect(
                host=cfg.get("host", ""), port=cfg.get("port", 3306),
                user=cfg.get("user", ""), password=cfg.get("password", ""),
                database=cfg.get("database", ""), charset="utf8mb4", autocommit=True)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT COUNT(*) FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'scene_knowledge_ref' "
                        "AND COLUMN_NAME = 'updated_by'", (cfg.get("database", ""),))
                    has_updated_by = cur.fetchone()[0]
                    if not has_updated_by:
                        cur.execute("DROP TABLE IF EXISTS scene_knowledge_ref")
                        cur.execute(_SCENE_KNOWLEDGE_REF_MYSQL_DDL)
                        log.info("[Issue #67] scene_knowledge_ref recreated with native MySQL DDL")
            finally:
                conn.close()
        except Exception as e:
            log.warning(f"[Issue #67] MySQL native DDL failed: {e}")

    log.info("[Issue #67] knowledge migration done")


def _migrate_knowledge():
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import get_meta_value, set_meta_value
    from src.kernel.repo_key import parse_repo_key, knowledge_obs_prefix
    from src.kernel.lock import acquire_lock, release_lock

    if get_meta_value("knowledge_migrate_done") == "1":
        log.info("[knowledge_migrate] migration already done, skip")
        return

    _lock_key = "knowledge_migrate"
    if not acquire_lock(_lock_key, ttl=600):
        log.info("[knowledge_migrate] migration lock contention, another instance is running, skip")
        return

    log.info("[knowledge_migrate] migration started")

    _restore_ok = False
    _obs_key_ok = False
    _file_path_ok = False

    try:
        with db_lock:
            c = db.cursor()
            c.execute(mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE)
            db.commit()
        _restore_ok = True
        log.info("[knowledge_migrate] restore archived records done")
    except Exception as e:
        log.warning(f"[knowledge_migrate] restore archived failed: {e}")


    try:
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
        with db_lock:
            rows = db.cursor().execute(
                mgmt_mig.SELECT_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE
            ).fetchall()
        updates = []
        for rid, repo_key, scope, agent_type, issue_num, obs_key, file_path in rows:
            provider, owner, repo = parse_repo_key(repo_key)
            new_prefix = knowledge_obs_prefix(repo_key)
            new_obs_key = obs_key
            if obs_key.startswith(new_prefix):
                continue
            elif scope == "member":
                for marker in ("member/", "agent/"):
                    idx = obs_key.find(marker)
                    if idx >= 0:
                        _rel = obs_key[idx:]
                        break
                else:
                    _rel = os.path.basename(obs_key)
                new_obs_key = f"{new_prefix}/{_rel}"
            elif obs_key.startswith("project-info/"):
                _fname = os.path.basename(obs_key)
                if scope == "baseline":
                    new_obs_key = f"{new_prefix}/project-info/{_fname}"
                else:
                    try:
                        from src.domains.mgmt.knowledge import knowledge_storage_key
                        new_obs_key = knowledge_storage_key(repo_key, scope, agent_type or "", issue_num or 0)
                    except Exception:
                        continue
            elif obs_key.startswith(f"knowledge/{owner}/{repo}"):
                new_obs_key = f"knowledge/{provider}/{obs_key[len('knowledge/'):]}"
            else:
                continue

            if new_obs_key == obs_key:
                continue

            if _storage:
                try:
                    _data = _storage.read_bytes(obs_key)
                    if not _data:
                        log.warning(f"[knowledge_migrate] OBS read empty for id={rid} old_key={obs_key}, skip")
                        continue
                    _storage.save_bytes(new_obs_key, _data)
                except Exception as e:
                    log.warning(f"[knowledge_migrate] OBS migrate failed id={rid}: {e}")
                    continue
            updates.append((new_obs_key, rid, obs_key))

        if updates:
            with db_lock:
                c = db.cursor()
                c.executemany(
                    mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_2,
                    [(u[0], u[1]) for u in updates])
                db.commit()
            if _storage:
                _deleted_keys = set()
                for _, _, _old_key in updates:
                    if _old_key in _deleted_keys:
                        continue
                    _deleted_keys.add(_old_key)
                    try:
                        _storage.delete_object(_old_key)
                    except Exception as e:
                        log.warning(f"[knowledge_migrate] OBS old key delete failed {_old_key}: {e}")
        _obs_key_ok = True
        log.info(f"[knowledge_migrate] obs_key normalization done ({len(updates)} rows)")
    except Exception as e:
        log.warning(f"[knowledge_migrate] obs_key normalization failed: {e}")

    try:
        with db_lock:
            rows = db.cursor().execute(
                mgmt_mig.SELECT_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_2
            ).fetchall()
        updates = []
        for rid, repo_key, file_path in rows:
            provider, owner, repo = parse_repo_key(repo_key)
            full_prefix = f"{provider}/{owner}/{repo}/"
            partial_prefix = f"{owner}/{repo}/"
            if file_path.startswith(full_prefix):
                continue
            elif file_path.startswith(partial_prefix):
                new_fp = f"{provider}/{file_path}"
            elif file_path.startswith("project-info/"):
                new_fp = f"{full_prefix}{file_path}"
            else:
                continue
            updates.append((new_fp, rid))

        if updates:
            with db_lock:
                c = db.cursor()
                c.executemany(
                    mgmt_mig.UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_3,
                    updates)
                db.commit()
        _file_path_ok = True
        log.info(f"[knowledge_migrate] file_path normalization done ({len(updates)} rows)")
    except Exception as e:
        log.warning(f"[knowledge_migrate] file_path normalization failed: {e}")

    try:
        if _restore_ok and _obs_key_ok and _file_path_ok:
            set_meta_value("knowledge_migrate_done", "1")
            log.info("[knowledge_migrate] migration done")
        else:
            log.warning("[knowledge_migrate] migration incomplete, will retry on next startup")
    finally:
        release_lock(_lock_key)


def _cleanup_stale_meta():
    try:
        c = db.cursor()
        c.execute(runtime_mig.DELETE_META)
        db.commit()
        log.info("Cleaned stale meta key: ws_feishu_app_id")
    except Exception as e:
        log.warning(f"Cleanup stale meta ws_feishu_app_id failed: {e}")


def _cleanup_old_latency_logs():
    try:
        from src.kernel.mysql_compat import get_db_backend
        is_mysql = get_db_backend() == "mysql"
        time_expr = "NOW() - INTERVAL 7 DAY" if is_mysql else "datetime('now', '-7 days')"
        with db_lock:
            c = db.cursor()
            from src.domains.insight import migrations_ddl as insight_mig
            c.execute(insight_mig.api_latency_prune(time_expr))
            deleted = c.rowcount
            db.commit()
        if deleted:
            log.info(f"Cleaned {deleted} old latency logs")
    except Exception as e:
        log.warning(f"Latency log cleanup failed: {e}")


def _cleanup_chat_shared_worker_runtime():
    try:
        from src.domains.runtime.engine.service import get_execution_mode, EXEC_MODE_REMOTE
        if get_execution_mode() == EXEC_MODE_REMOTE:
            return
    except Exception:
        pass
    try:
        with db_lock:
            c = db.cursor()
            rows = c.execute(runtime_mig.SELECT_CHAT_AGENT_SESSION__CLEANUP_CHAT_SHARED_WORKER_R).fetchall()
            changed = 0
            for cid, _rid, name in rows:
                local = c.execute(
                    runtime_mig.SELECT_AGENT_RUNTIMES__CLEANUP_CHAT_SHARED_WORKER_R,
                    ((name or "").lower(),)).fetchone()
                new_rid = local[0] if local else 0
                c.execute(runtime_mig.UPDATE_CHAT_AGENT_SESSION, (new_rid, cid))
                changed += 1
            if changed:
                db.commit()
                log.info(f"chat config worker->local direct: {changed} rows")
    except Exception as e:
        log.warning(f"cleanup chat shared-worker runtime failed: {e}")


def _align_agent_enable():
    try:
        with db_lock:
            c = db.cursor()
            done = c.execute(runtime_mig.SELECT_META__ALIGN_AGENT_ENABLE).fetchone()[0]
            if done:
                return
            _ensure_column(c, "agent_type", "enable", "INTEGER DEFAULT 1")
            _ensure_column(c, "devops_agent_session", "enable", "INTEGER DEFAULT 1")
            c.execute(
                runtime_mig.UPDATE_DEVOPS_AGENT_SESSION
            )
            c.execute(runtime_mig.UPSERT_META__ALIGN_AGENT_ENABLE)
            db.commit()
            log.info(runtime_mig.SQL_AGENT_TYPE)
    except Exception as e:
        log.warning(f"Align agent enable failed: {e}")


def _drop_chat_session_repo_unique(c):
    row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='chat_agent_session'").fetchone()
    if not row or not row[0]:
        return False
    if "repo_key text unique" not in row[0].lower():
        return False
    info = c.execute("PRAGMA table_info(chat_agent_session)").fetchall()
    cols = [r[1] for r in info]
    col_defs = []
    for r in info:
        _cid, name, typ, notnull, dflt, pk = r
        d = f'"{name}" {typ or ""}'.rstrip()
        if notnull:
            d += " NOT NULL"
        if dflt is not None:
            d += " DEFAULT " + str(dflt)
        if pk:
            d += " PRIMARY KEY"
        col_defs.append(d)
    c.execute("CREATE TABLE chat_agent_session_new (" + ", ".join(col_defs) + ")")
    c.execute(runtime_mig.chat_agent_session_new_insert_select(cols))
    c.execute(runtime_mig.DROP_CHAT_AGENT_SESSION)
    c.execute("ALTER TABLE chat_agent_session_new RENAME TO chat_agent_session")
    return True


def _rebuild_agent_runtimes_inst_key(c):
    row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_runtimes'").fetchone()
    if not row or not row[0]:
        return False
    sql = row[0].lower()
    if "unique" not in sql:
        return False
    import re as _re
    uniq_match = _re.search(r'unique\s*\([^)]+\)', sql)
    if not uniq_match:
        return False
    uniq_clause = uniq_match.group(0)
    if "credential_id" in uniq_clause and "host_name" in uniq_clause:
        return False
    c.execute(runtime_mig.DELETE_AGENT_RUNTIMES)
    cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
    c.execute(_AGENT_RUNTIMES_DDL.replace("CREATE TABLE IF NOT EXISTS agent_runtimes", "CREATE TABLE agent_runtimes_new"))
    new_cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes_new)").fetchall()]
    common_cols = [col for col in cols if col in new_cols]
    c.execute(runtime_mig.agent_runtimes_new_insert_select(common_cols))
    c.execute(runtime_mig.DROP_AGENT_RUNTIMES)
    c.execute("ALTER TABLE agent_runtimes_new RENAME TO agent_runtimes")
    return True


def _alter_skill_files_if_needed() -> str:
    try:
        from src.kernel.session_manager import db
        rows = db.execute(
            "SELECT DATA_TYPE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='agent_tasks' "
            "AND COLUMN_NAME='skill_files'"
        ).fetchall()
        if rows and rows[0][0] == "mediumtext":
            return ""
        return runtime_mig.ALTER_AGENT_TASKS
    except Exception:
        return runtime_mig.ALTER_AGENT_TASKS__ALTER_SKILL_FILES_IF_NEEDED


def _tasks_to_issue_rename_pre_create():
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "tasks" not in _tables:
                return
            if "issue" in _tables:
                _issue_cnt = c.execute(runtime_mig.SELECT_ISSUE__TASKS_TO_ISSUE_RENAME_PRE_CR).fetchone()[0]
                _tasks_cnt = c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
                if _issue_cnt == 0 and _tasks_cnt > 0:
                    c.execute(runtime_mig.DROP_ISSUE)
                    c.execute("ALTER TABLE tasks RENAME TO issue")
                    db.commit()
                    log.info(f"Phase B1: tasks -> issue (dropped empty issue, renamed), {_tasks_cnt} rows")
                else:
                    log.info(f"Phase B1: issue already exists ({_issue_cnt} rows), rename skipped")
                return
            c.execute("ALTER TABLE tasks RENAME TO issue")
            db.commit()
            log.info("Phase B1: tasks -> issue (structure unchanged)")
    except Exception as e:
        log.warning(f"Phase B1 tasks->issue pre-create rename failed: {e}")


def _migrate_global_bot_token_to_db():
    from src.kernel.lock import acquire_lock, release_lock
    if not acquire_lock("migrate_global_bot_token", ttl=60):
        return
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        if get_meta_value("global_bot_token_migrated") == "1":
            return
        import json, os
        _gbt_path = os.path.join(_CONFIG_DIR, "global-bot-token.json")
        if not os.path.exists(_gbt_path):
            return
        with open(_gbt_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        def _is_valid_token(val):
            if not val or not isinstance(val, str):
                return False
            if "..." in val:
                return False
            return len(val) >= 20
        def _migrate_field(meta_key, file_key, validator=None):
            db_val = get_meta_value(meta_key)
            if db_val:
                return
            file_val = data.get(file_key)
            if not file_val:
                return
            if validator and not validator(file_val):
                log.warning(f"Issue #345: skip migrating {file_key} (looks like placeholder: len={len(str(file_val))})")
                return
            if isinstance(file_val, list):
                set_meta_value(meta_key, json.dumps(file_val))
            else:
                set_meta_value(meta_key, str(file_val))
        _migrate_field("global_bot_gitcode_token", "gitcode_api_token", _is_valid_token)
        _migrate_field("global_bot_github_token", "github_bot_token", _is_valid_token)
        _migrate_field("global_bot_github_username", "github_bot_username")
        _migrate_field("global_bot_usernames", "bot_usernames")
        _migrate_field("webhook_url", "webhook_url")
        _migrate_field("gitcode_webhook_token", "gitcode_webhook_token")
        if not get_meta_value("gitcode_webhook_token"):
            _migrate_field("gitcode_webhook_token", "webhook_secret")
        set_meta_value("global_bot_token_migrated", "1")
        log.info("Issue #345: Global bot token migrated from file to DB meta")
        _old_status = get_meta_value("global_bot_token_status") or ""
        if _old_status:
            set_meta_value("global_gitcode_bot_token_status", _old_status)
            set_meta_value("global_github_bot_token_status", _old_status)
            set_meta_value("global_bot_token_status", "")
            log.info(f"R21.2.9: migrated global_bot_token_status='{_old_status}' to per-provider keys")
    finally:
        release_lock("migrate_global_bot_token")


def _migrate_tables():
    try:
        from src.kernel.session_manager import _backup_db, _db_path
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            _need_backup = "backend_agents" in _tables
            if not _need_backup:
                for _t in ("devops_agent_session", "agent_type", "chat_agent_session", "chat_conversations", "vod_conversations", "events"):
                    if _t in _tables:
                        _cols = [r[1] for r in c.execute(f"PRAGMA table_info({_t})").fetchall()]
                        if any(col.startswith("backend") for col in _cols):
                            _need_backup = True
                            break
            if _need_backup:
                _backup_db(_db_path, tag="pre-m0")
                try:
                    c.execute(runtime_mig.INSERT_IGNORE_META)
                    db.commit()
                except Exception:
                    pass
    except Exception as e:
        log.warning(f"Pre-migration backup skipped: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "issue" not in _tables and "tasks" in _tables:
                c.execute("ALTER TABLE tasks RENAME TO issue")
                db.commit()
                log.info("Migrated table tasks -> issue (Phase B1, 结构不变)")
            elif "issue" in _tables:
                log.info("issue table already exists (Phase B1 rename skipped)")
    except Exception as e:
        log.warning(f"tasks->issue rename failed: {e}")
    migrations = [
        "ALTER TABLE agent_type_config ADD COLUMN parent_agent_type TEXT DEFAULT ''",
        "ALTER TABLE user_skills ADD COLUMN agent_type TEXT DEFAULT ''",
        *runtime_mig.ALTERS_SESSION_EVENT_COLUMNS,
        _alter_skill_files_if_needed(),
        *runtime_mig.ALTERS_ENGINE_CREDENTIAL_COLUMNS,
        *mgmt_mig.ALTERS_USER_AND_KNOWLEDGE_COLUMNS,
        *runtime_mig.ALTERS_SKILL_ENGINE_COLUMNS,
        *mgmt_mig.ALTERS_SCENE_COLUMNS,
        *runtime_mig.ALTERS_SCENE_CATEGORY_EVENT_SKIPPED,
        *mgmt_mig.ALTERS_USER_FEEDBACK_COLUMNS,
    ]
    _category_slugs = [
        ("general", "通用"), ("mobile", "移动开发"), ("cloud-native", "云原生"),
        ("iac", "IaC"), ("skill-dev", "技能开发"), ("ai", "AI应用"), ("content", "内容创作"),
    ]
    for slug, name in _category_slugs:
        try:
            with db_lock:
                db.execute(runtime_mig.UPDATE_SCENE_CATEGORY, (slug, name))
                db.commit()
        except Exception:
            pass
    for sql in migrations:
        try:
            with db_lock:
                if "DROP COLUMN" in sql or "RENAME COLUMN" in sql or "MODIFY COLUMN" in sql:
                    _destructive_ddl(db.cursor(), sql, kind_hint="cleanup")
                else:
                    db.execute(sql)
                db.commit()
        except Exception:
            pass
    try:
        _rebuild_scene_market_unique()
    except Exception as e:
        log.warning(f"Scene market unique rebuild failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "chat_config" in _tables:
                c.execute("SELECT user_id, backend, skill, feishu_app_id, feishu_app_secret FROM chat_config")
                for r in c.fetchall():
                    if not r[0]:
                        continue
                    sid = f"sess-cfg-{r[0]}"
                    c.execute(runtime_mig.UPSERT_CHAT_AGENT_SESSION,
                              (sid, r[0], "", r[1] or "opencode", r[2] or ""))
                db.commit()
                log.info("Migrated chat_config -> chat_agent_session")
    except Exception as e:
        log.warning(f"Migrate chat_config failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            ba_cols = [r[1] for r in c.execute("PRAGMA table_info(backend_agents)").fetchall()]
            if "id" not in ba_cols or "scope" not in ba_cols:
                c.execute("ALTER TABLE backend_agents RENAME TO backend_agents_old")
                c.execute("""
                    CREATE TABLE backend_agents (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        display_name TEXT DEFAULT '',
                        installed INTEGER DEFAULT 0,
                        cli_path TEXT DEFAULT '',
                        version TEXT DEFAULT '',
                        healthy INTEGER DEFAULT 0,
                        pip_package TEXT DEFAULT '',
                        scope TEXT DEFAULT 'global',
                        owner_id TEXT DEFAULT '',
                        updated_at TEXT DEFAULT (datetime('now')),
                        UNIQUE (name, scope, owner_id)
                    )
                """)
                try:
                    c.execute("SELECT name, display_name, installed, cli_path, version, healthy, pip_package, updated_at FROM backend_agents_old")
                    for r in c.fetchall():
                        c.execute("INSERT OR IGNORE INTO backend_agents (name, display_name, installed, cli_path, version, healthy, pip_package, scope, owner_id, updated_at) VALUES (?,?,?,?,?,?,?,'global','',?)",
                                  (r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]))
                except Exception:
                    pass
                c.execute("DROP TABLE backend_agents_old")
                db.commit()
                log.info("Rebuilt backend_agents table (id+scope+owner_id)")
    except Exception as e:
        log.warning(f"Rebuild backend_agents failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            from src.domains.mgmt.user.db import ensure_default_backend, get_backend_id_by_name
            default_id = ensure_default_backend("opencode") or 0
            cols = [r[1] for r in c.execute("PRAGMA table_info(devops_agent_session)").fetchall()]
            if "backend" in cols and "backend_id" in cols:
                c.execute(runtime_mig.SELECT_DEVOPS_AGENT_SESSION)
                for r in c.fetchall():
                    bid = get_backend_id_by_name(r[0]) or ensure_default_backend(r[0]) or default_id
                    c.execute(runtime_mig.UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES_3, (bid, r[0]))
                c.execute(runtime_mig.UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES, (default_id,))
            acols = [r[1] for r in c.execute("PRAGMA table_info(agent_type)").fetchall()]
            if "default_backend" in acols and "default_backend_id" in acols:
                c.execute(runtime_mig.SELECT_AGENT_TYPE)
                for r in c.fetchall():
                    bid = get_backend_id_by_name(r[0]) or ensure_default_backend(r[0]) or default_id
                    c.execute(runtime_mig.UPDATE_AGENT_TYPE__MIGRATE_TABLES, (bid, r[0]))
                c.execute(runtime_mig.UPDATE_AGENT_TYPE, (default_id,))
            ccols = [r[1] for r in c.execute("PRAGMA table_info(chat_agent_session)").fetchall()]
            if "backend" in ccols and "backend_id" in ccols:
                c.execute(runtime_mig.SELECT_CHAT_AGENT_SESSION)
                for r in c.fetchall():
                    bid = get_backend_id_by_name(r[0]) or ensure_default_backend(r[0]) or default_id
                    c.execute(runtime_mig.UPDATE_CHAT_AGENT_SESSION__MIGRATE_TABLES_2, (bid, r[0]))
                c.execute(runtime_mig.UPDATE_CHAT_AGENT_SESSION__MIGRATE_TABLES, (default_id,))
            db.commit()
            log.info("Migrated backend -> backend_id across agent tables")
    except Exception as e:
        log.warning(f"Migrate backend->backend_id failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT lower(name) AS ln FROM backend_agents GROUP BY lower(name) HAVING COUNT(*)>1")
            dup_groups = [r[0] for r in c.fetchall()]
            for ln in dup_groups:
                c.execute("SELECT id FROM backend_agents WHERE lower(name)=? ORDER BY id ASC LIMIT 1", (ln,))
                keep_id = c.fetchone()[0]
                c.execute("SELECT id, name FROM backend_agents WHERE lower(name)=? AND id!=? ORDER BY id ASC", (ln, keep_id))
                dup_rows = c.fetchall()
                for did, dname in dup_rows:
                    for tbl, col in [("devops_agent_session", "backend_id"), ("agent_type", "default_backend_id"), ("chat_agent_session", "backend_id")]:
                        try:
                            c.execute(f"UPDATE {tbl} SET {col}=? WHERE {col}=?", (keep_id, did))
                        except Exception:
                            pass
                    c.execute("DELETE FROM backend_agents WHERE id=?", (did,))
                    log.info(f"backend_agents dedup: merged '{dname}' (id={did}) -> id={keep_id}")
            db.commit()
    except Exception as e:
        log.warning(f"backend_agents dedup failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            for tbl in ["vod_bot_config", "chat_config", "im_channels", "user_im_bindings", "agent_registry"]:
                c.execute(f"DROP TABLE IF EXISTS {tbl}")
            db.commit()
    except Exception:
        pass
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "repo_im_group_binding" in _tables:
                bcols = [r[1] for r in c.execute("PRAGMA table_info(repo_im_group_binding)").fetchall()]
                if "account" in bcols and "im_app_id" in bcols:
                    c.execute(runtime_mig.UPDATE_REPO_IM_GROUP_BINDING)
                    _ok = _destructive_ddl(c, runtime_mig.ALTER_REPO_IM_GROUP_BINDING,
                                           kind_hint="cleanup")
                    db.commit()
                    if _ok:
                        log.info("Migrated repo_im_group_binding: account -> im_app_id (dropped account)")
                bcols2 = [r[1] for r in c.execute("PRAGMA table_info(repo_im_group_binding)").fetchall()]
                if "chat_id" in bcols2 and "im_chat_id" not in bcols2:
                    _ok = _destructive_ddl(c, runtime_mig.ALTER_REPO_IM_GROUP_BINDING__MIGRATE_TABLES,
                                           kind_hint="cleanup")
                    db.commit()
                    if _ok:
                        log.info("Migrated repo_im_group_binding: chat_id -> im_chat_id")
    except Exception as e:
        log.warning(f"Migrate repo_im_group_binding columns failed: {e}")
    try:
        from src.domains.mgmt.user.db import get_global_bot_usernames, get_global_github_bot_username
        _us = get_global_bot_usernames()
        _gitcode_bot_name = _us[0] if _us else ""
        _github_bot_name = get_global_github_bot_username()
        with db_lock:
            c = db.cursor()
            if _gitcode_bot_name:
                c.execute(
                    mgmt_mig.UPDATE_MANAGED_REPOS,
                    (_gitcode_bot_name,))
                _gc_rows = c.rowcount
            else:
                _gc_rows = 0
            if _github_bot_name:
                c.execute(
                    mgmt_mig.UPDATE_MANAGED_REPOS__MIGRATE_TABLES,
                    (_github_bot_name,))
                _gh_rows = c.rowcount
            else:
                _gh_rows = 0
            if _github_bot_name and _gitcode_bot_name and _github_bot_name != _gitcode_bot_name:
                c.execute(
                    mgmt_mig.UPDATE_MANAGED_REPOS__MIGRATE_TABLES_2,
                    (_github_bot_name, _gitcode_bot_name))
                _fix_rows = c.rowcount
            else:
                _fix_rows = 0
            db.commit()
            log.info(f"Migrated bot_username: gitcode={_gc_rows}, github={_gh_rows}, cross-platform-fix={_fix_rows}")
    except Exception as e:
        log.warning(f"Migrate bot_username placeholder failed: {e}")
    try:
        _migrate_global_bot_token_to_db()
    except Exception as e:
        log.warning(f"Issue #345: migrate global bot token to DB failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "agent_sessions" in _tables and "devops_agent_session" not in _tables:
                c.execute("ALTER TABLE agent_sessions RENAME TO devops_agent_session")
                db.commit()
                log.info("Migrated table agent_sessions -> devops_agent_session")
            elif "agent_sessions" in _tables and "devops_agent_session" in _tables:
                c.execute(runtime_mig.INSERT_IGNORE_DEVOPS_AGENT_SESSION)
                c.execute("DROP TABLE agent_sessions")
                db.commit()
                log.info(runtime_mig.SQL_DEVOPS_AGENT_SESSION)
    except Exception as e:
        log.warning(f"Migrate agent_sessions table failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "agent_type_config" in _tables:
                c.execute("SELECT agent_type, display_name, description, default_backend, icon, order_num, subscribe_events FROM agent_type_config WHERE order_num>0")
                for r in c.fetchall():
                    c.execute(
                        runtime_mig.INSERT_IGNORE_AGENT_TYPE__MIGRATE_TABLES,
                        (r[0], r[1], r[2] or "", r[3] or "opencode", r[4] or "", r[5] or 0, r[6] or '[]')
                    )
                c.execute("SELECT agent_type, display_name, description, parent_agent_type, skill_path FROM agent_type_config WHERE parent_agent_type!=''")
                for r in c.fetchall():
                    c.execute(
                        runtime_mig.INSERT_IGNORE_SKILL,
                        (r[0], r[1], r[2] or "", r[3] or "", r[4] or r[0])
                    )
                db.commit()
                log.info("Migrated agent_type_config -> agent_type + skill")
    except Exception as e:
        log.warning(f"Migrate agent_type_config failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "user_skills" in _tables:
                c.execute("SELECT user_id, skill_name, agent_type, description, parent_agent_type FROM user_skills")
                for r in c.fetchall():
                    c.execute(
                        runtime_mig.INSERT_IGNORE_SKILL__MIGRATE_TABLES,
                        (r[1], r[1], r[3] or "", r[2] or "", r[1], str(r[0]))
                    )
                db.commit()
                log.info("Migrated user_skills -> skill (scope=user)")
    except Exception as e:
        log.warning(f"Migrate user_skills failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            for tbl in ["agent_type_config", "user_skills", "repo_skill_mapping"]:
                c.execute(f"DROP TABLE IF EXISTS {tbl}")
            db.commit()
            log.info("Dropped legacy tables: agent_type_config, user_skills, repo_skill_mapping")
    except Exception as e:
        log.warning(f"Drop legacy skill tables failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(devops_agent_session)").fetchall()]
            if "oc_session_id" in cols and "backend_session_id" in cols:
                c.execute(runtime_mig.UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES_2)
                db.commit()
                log.info("Migrated devops_agent_session oc_session_id -> backend_session_id")
    except Exception as e:
        log.warning(f"Migrate devops_agent_session oc_session_id failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(vod_conversations)").fetchall()]
            if "feishu_chat_id" in cols:
                _ok = _destructive_ddl(c, runtime_mig.ALTER_VOD_CONVERSATIONS,
                                       kind_hint="cleanup")
                _skipped = [] if _ok else ["feishu_chat_id->im_chat_id"]
            else:
                _ok, _skipped = True, []
            if "feishu_chat_name" in cols:
                _ok2 = _destructive_ddl(c, runtime_mig.ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES,
                                        kind_hint="cleanup")
                _ok = _ok and _ok2
                if not _ok2:
                    _skipped.append("feishu_chat_name->im_channel_name")
            if "oc_session_id" in cols:
                _ok3 = _destructive_ddl(c, runtime_mig.ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES_2,
                                        kind_hint="cleanup")
                _ok = _ok and _ok3
                if not _ok3:
                    _skipped.append("oc_session_id->backend_session_id")
            cols = [r[1] for r in c.execute("PRAGMA table_info(vod_conversations)").fetchall()]
            if "im_provider" not in cols:
                c.execute(runtime_mig.ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES_3)
            db.commit()
            if _ok:
                log.info("Migrated vod_conversations fields to im_* / backend_session_id")
            else:
                log.warning(f"vod_conversations 部分迁移被 min_code_version 门槛拦截"
                            f"（升级后自动重试）: {_skipped}")
    except Exception as e:
        log.warning(f"Migrate vod_conversations fields failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(chat_conversations)").fetchall()]
            if "session_id" in cols and "backend_session_id" in cols:
                c.execute(runtime_mig.UPDATE_CHAT_CONVERSATIONS)
                db.commit()
                log.info("Migrated chat_conversations session_id -> backend_session_id")
    except Exception as e:
        log.warning(f"Migrate chat_conversations session_id failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            for _tbl in ("devops_agent_session", "chat_agent_session"):
                _cols = [r[1] for r in c.execute(f"PRAGMA table_info({_tbl})").fetchall()]
                if "skill" not in _cols or "skill_id" not in _cols:
                    continue
                c.execute(runtime_mig.SELECT_SKILL__MIGRATE_TABLES)
                _name2id = {r[1]: r[0] for r in c.fetchall()}
                c.execute(f"SELECT id, skill FROM {_tbl} WHERE skill IS NOT NULL AND skill!='' AND (skill_id IS NULL OR skill_id=0)")
                _rows = c.fetchall()
                _updated = 0
                for _sid, _sname in _rows:
                    _sname = (_sname or "").strip()
                    _id = _name2id.get(_sname)
                    if _id:
                        c.execute(f"UPDATE {_tbl} SET skill_id=? WHERE id=?", (_id, _sid))
                        _updated += 1
                db.commit()
                if _updated:
                    log.info(f"Migrated {_tbl}.skill_name -> skill_id ({_updated} rows)")
    except Exception as e:
        log.warning(f"Migrate skill_name -> skill_id failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "backend_agents" in _tables and "agent_runtimes" in _tables:
                _copy_backend_to_runtime(c)
                c.execute("DROP TABLE backend_agents")
                db.commit()
                log.info("Migrated backend_agents -> agent_runtimes (data copied, old dropped)")
            elif "backend_agents" in _tables and "agent_runtimes" not in _tables:
                c.execute("ALTER TABLE backend_agents RENAME TO agent_runtimes")
                _ensure_column(c, "agent_runtimes", "credential_id", "INTEGER DEFAULT 0")
                _ensure_column(c, "agent_runtimes", "provider", "TEXT DEFAULT ''")
                _ensure_column(c, "agent_runtimes", "binary", "TEXT DEFAULT ''")
                _ensure_column(c, "agent_runtimes", "status", "TEXT DEFAULT 'offline'")
                _ensure_column(c, "agent_runtimes", "last_seen_at", "TEXT DEFAULT NULL")
                db.commit()
                log.info("Migrated backend_agents -> agent_runtimes (rename)")
    except Exception as e:
        log.warning(f"Migrate backend_agents -> agent_runtimes failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            _rename_map = {
                "devops_agent_session": [("backend_id", "runtime_id"), ("backend_session_id", "runtime_session_id")],
                "agent_type": [("default_backend_id", "default_runtime_id")],
                "chat_agent_session": [("backend_id", "runtime_id"), ("backend_session_id", "runtime_session_id"), ("backend", "runtime")],
                "chat_conversations": [("backend_session_id", "runtime_session_id")],
                "vod_conversations": [("backend_session_id", "runtime_session_id")],
                "events": [("backend", "runtime")],
            }
            for tbl, cols in _rename_map.items():
                if tbl not in _tables:
                    continue
                for old, new in cols:
                    _rename_column_if_exists(c, tbl, old, new)
            db.commit()
            log.info("Renamed backend* -> runtime* columns (M0)")
    except Exception as e:
        log.warning(f"Rename backend* -> runtime* columns failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_type", "enable", "INTEGER DEFAULT 1")
            _ensure_column(c, "devops_agent_session", "enable", "INTEGER DEFAULT 1")
            db.commit()
            log.info("Added enable column to agent_type / devops_agent_session")
    except Exception as e:
        log.warning(f"Add enable column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_agent_session", "subscribe_events", "TEXT DEFAULT '[]'")
            db.commit()
            log.info("Added subscribe_events column to devops_agent_session")
    except Exception as e:
        log.warning(f"Add subscribe_events column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "chat_conversations", "conv_type", "TEXT DEFAULT 'general'")
            _ensure_column(c, "chat_conversations", "issue_number", "INTEGER DEFAULT 0")
            db.commit()
            log.info("Added conv_type / issue_number to chat_conversations")
    except Exception as e:
        log.warning(f"Add chat conversation type failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_tasks", "issue_session_id", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "project_info_files", "TEXT DEFAULT '{}'")
            _ensure_column(c, "agent_tasks", "project_info_meta", "TEXT DEFAULT '{}'")
            _ensure_column(c, "agent_tasks", "knowledge_files", "TEXT DEFAULT '{}'")
            _ensure_column(c, "agent_tasks", "skill_id", "INTEGER DEFAULT 0")
            db.commit()
            log.info("Added issue_session_id / project_info_* / knowledge_files / skill_id columns to agent_tasks")
    except Exception as e:
        log.warning(f"Add agent_tasks issue isolation columns failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "issue_agent_session", "session_engine", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added issue_agent_session.session_engine column")
    except Exception as e:
        log.warning(f"Add issue_agent_session.session_engine column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "managed_repos", "deploy_url", "VARCHAR(512) DEFAULT ''")
            for _cred_col in ("bot_gitcode_token", "gitcode_webhook_token",
                              "bot_github_token", "github_webhook_token"):
                _ensure_column(c, "managed_repos", _cred_col, "TEXT DEFAULT ''")
            db.commit()
            log.info("Added managed_repos.deploy_url column")
    except Exception as e:
        log.warning(f"Add managed_repos.deploy_url column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "managed_repos", "host_status", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added managed_repos.host_status column")
    except Exception as e:
        log.warning(f"Add managed_repos.host_status column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "managed_repos", "webhook_url", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added managed_repos.webhook_url column")
    except Exception as e:
        log.warning(f"Add managed_repos.webhook_url column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "skill", "category_id", "INTEGER DEFAULT 0")
            db.commit()
            log.info("Added skill.category_id column")
    except Exception as e:
        log.warning(f"Add skill.category_id column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "advanced_options", "TEXT DEFAULT '{}'")
            _ensure_column(c, "devops_pipeline_scene", "created_by", "TEXT DEFAULT ''")
            _ensure_column(c, "devops_pipeline_scene", "icon", "TEXT DEFAULT ''")
            _ensure_column(c, "devops_pipeline_scene", "scene_type", "TEXT DEFAULT 'standard'")
            db.commit()
            log.info("Added devops_pipeline_scene.advanced_options + created_by + icon + scene_type columns")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.advanced_options/created_by/scene_type column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "pr_subscription_enabled", "INTEGER NOT NULL DEFAULT 0")
            db.commit()
            c.execute(mgmt_mig.UPDATE_DEVOPS_PIPELINE_SCENE__MIGRATE_TABLES)
            _migrated = c.rowcount
            db.commit()
            if _migrated:
                log.info(f"Migrated {_migrated} pr_subscription scenes → standard + pr_subscription_enabled=1")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.pr_subscription_enabled column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "linked_repos", "TEXT DEFAULT '[]'")
            db.commit()
            log.info("Added devops_pipeline_scene.linked_repos column")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.linked_repos column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "naming", "TEXT DEFAULT '{}'")
            db.commit()
            log.info("Added devops_pipeline_scene.naming column")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.naming column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "devops_pipeline_scene", "deploy_url", "VARCHAR(512) DEFAULT ''")
            db.commit()
            log.info("Added devops_pipeline_scene.deploy_url column")
    except Exception as e:
        log.warning(f"Add devops_pipeline_scene.deploy_url column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "scene_id", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added events.scene_id column")
    except Exception as e:
        log.warning(f"Add events.scene_id column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "structured_output", "MEDIUMTEXT DEFAULT NULL")
            db.commit()
            log.info("Added events.structured_output column")
    except Exception as e:
        log.warning(f"Add events.structured_output column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "failed_node", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added events.failed_node column")
    except Exception as e:
        log.warning(f"Add events.failed_node column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "cascade_reason", "VARCHAR(64) DEFAULT ''")
            _ensure_column(c, "events", "report_missing", "INTEGER DEFAULT 0")
            _ensure_column(c, "events", "triggered_by", "VARCHAR(64) DEFAULT ''")
            _ensure_column(c, "events", "cascade_task_status", "VARCHAR(32) DEFAULT ''")
            _ensure_column(c, "events", "cascade_prev_event_status", "VARCHAR(32) DEFAULT ''")
            db.commit()
            log.info("Added events cascade compensation columns (Issue #1938)")
    except Exception as e:
        log.warning(f"Add events cascade compensation columns failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_runtimes", "busy_slots", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "agent_runtimes", "max_concurrent", "INTEGER NOT NULL DEFAULT 20")
            _ensure_column(c, "agent_tasks", "attempts", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "agent_tasks", "pool_agent_type", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "affinity_runtime_id", "INTEGER DEFAULT 0")
            _ensure_column(c, "agent_tasks", "pending_since", "TEXT DEFAULT NULL")
            _ensure_column(c, "agent_tasks", "trace_id", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "pipeline_trace_id", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "trace_context", "TEXT DEFAULT ''")
            _ensure_column(c, "obs_runtime_samples", "online", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_rules", "repeat_sec", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_rules", "aggregate_mode", "TEXT NOT NULL DEFAULT 'none'")
            _ensure_column(c, "obs_alert_rules", "aggregate_window_sec", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_rules", "notify_window_json", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "obs_alert_rules", "escalate_json", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "obs_alert_events", "notify_count", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_events", "last_notified_at", "TEXT DEFAULT ''")
            _ensure_column(c, "obs_alert_events", "escalated_at", "TEXT DEFAULT ''")
            _ensure_column(c, "obs_alert_events", "notify_deferred", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(c, "obs_alert_rules", "kind", "TEXT NOT NULL DEFAULT 'metric'")
            _ensure_column(c, "obs_alert_events", "source", "TEXT NOT NULL DEFAULT 'monitor'")
            for _t in ("obs_llm_usage", "obs_llm_usage_archive"):
                _ensure_column(c, _t, "run_id", "TEXT DEFAULT ''")
                _ensure_column(c, _t, "run_kind", "TEXT DEFAULT 'task'")
            try:
                c.execute("CREATE INDEX IF NOT EXISTS idx_obs_llm_run ON obs_llm_usage(run_kind, run_id)")
            except Exception as _ie:
                log.warning(f"db_setup: create idx_obs_llm_run failed: {_ie}")
            db.commit()
            log.info("Added cluster columns: agent_runtimes.busy_slots/max_concurrent, agent_tasks.attempts/pool_agent_type/affinity_runtime_id")
    except Exception as e:
        log.warning(f"Add cluster columns failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_runtimes", "local_skills", "TEXT DEFAULT '[]'")
            _ensure_column(c, "agent_runtimes", "pending_skill_scan", "INTEGER DEFAULT 0")
            _ensure_column(c, "agent_runtimes", "skill_scan_result", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_runtimes", "agent_tags", "TEXT DEFAULT '[]'")
            db.commit()
            log.info("Added local_skills / pending_skill_scan / skill_scan_result / agent_tags columns to agent_runtimes")
    except Exception as e:
        log.warning(f"Add local_skills column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            if _drop_chat_session_repo_unique(c):
                db.commit()
                log.info("Rebuilt chat_agent_session: removed stale UNIQUE(repo_key) constraint")
    except Exception as e:
        log.warning(f"Drop chat_agent_session UNIQUE(repo_key) failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            if "runtime_credentials" in _tables:
                _ensure_column(c, "runtime_credentials", "last_ip", "TEXT DEFAULT ''")
                _ensure_column(c, "runtime_credentials", "owner_name", "TEXT DEFAULT ''")
                _ensure_column(c, "runtime_credentials", "cpu_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "memory_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "disk_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "load_avg", "TEXT DEFAULT ''")
                _ensure_column(c, "runtime_credentials", "spec", "TEXT DEFAULT ''")
                _ensure_column(c, "runtime_credentials", "tmp_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "bandwidth_percent", "REAL DEFAULT 0")
                _ensure_column(c, "runtime_credentials", "bandwidth_mbps", "REAL DEFAULT 0")
                c.execute(runtime_mig.DELETE_RUNTIME_CREDENTIALS)
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_runtime_credentials_name ON runtime_credentials(name)")
                db.commit()
            if "agent_runtimes" in _tables:
                _rebuilt = _rebuild_agent_runtimes_inst_key(c)
                if _rebuilt:
                    log.info("Rebuilt agent_runtimes: unique key -> (credential_id, name, scope, owner_id)")
            db.commit()
    except Exception as e:
        log.warning(f"Migrate agent_runtimes instance unique key failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_runtimes", "tags", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "pool_tag", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added tags/pool_tag columns for engine tagging")
    except Exception as e:
        log.warning(f"Add engine tagging columns failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "event_action_filter", "block_changes", "TEXT DEFAULT ''")
            _ensure_column(c, "event_action_filter", "vcs_source", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added event_action_filter.block_changes + vcs_source columns")
    except Exception as e:
        log.warning(f"Add event_action_filter columns failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "issue", "parent_issue_number", "INTEGER DEFAULT 0")
            _ensure_column(c, "issue", "is_subtask_mode", "INTEGER DEFAULT 0")
            _ensure_column(c, "chat_messages", "task_id", "TEXT")
            _ensure_column(c, "chat_messages", "generate_status", "INTEGER DEFAULT NULL")
            _ensure_column(c, "chat_messages", "deleted", "INTEGER DEFAULT 0")
            db.commit()
        log.info("Added parent_issue_number/is_subtask_mode to issue + task_id/generate_status/deleted to chat_messages")
    except Exception as e:
        log.warning(f"Add multi-task columns failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "issue", "stage", "TEXT DEFAULT 'vod'")
            _ensure_column(c, "issue", "owner_agent", "TEXT DEFAULT 'vod'")
            _ensure_column(c, "issue", "scene_id", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "scene_user_id", "VARCHAR(36) DEFAULT ''")
            _ensure_column(c, "issue", "allow_scene_override", "INTEGER DEFAULT 0")
            _ensure_column(c, "issue", "a2a_seq", "INTEGER")
            _ensure_column(c, "issue", "parent_issue_id", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "updated_at", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "carried_context", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_candidate_sha", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_target_env", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_evidence_ref", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_approved_by", "VARCHAR(36) DEFAULT ''")
            _ensure_column(c, "issue", "release_approved_at", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_result", "TEXT DEFAULT ''")
            _ensure_column(c, "issue", "release_failure_reason", "TEXT DEFAULT ''")
            db.commit()
    except Exception as e:
        log.warning(f"Phase B2 issue 收编字段补列失败: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _has_issue_state = bool(c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='issue_state'").fetchone())
        if _has_issue_state:
            with db_lock:
                c = db.cursor()
                c.execute(
                    runtime_mig.UPDATE_ISSUE)
            _backfilled = c.rowcount
            db.commit()
        else:
            _backfilled = 0
        log.info(f"Phase B2: issue 收编 issue_state 字段完成（补列 + 回填 {_backfilled} 行）")
    except Exception as e:
        log.warning(f"Phase B2 issue 收编 issue_state 字段失败: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "event_thread", "task_id", "TEXT DEFAULT ''")
            _ensure_column(c, "event_thread", "generate_status", "INTEGER DEFAULT NULL")
            db.commit()
        log.info("Added task_id/generate_status columns to event_thread")
    except Exception as e:
        log.warning(f"Add event_thread task_id/generate_status columns failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_tasks", "pool_engine_ids", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "user_gitcode_token", "TEXT DEFAULT ''")
            _ensure_column(c, "agent_tasks", "pool_engine_source", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added pool_engine_ids column to agent_tasks")
    except Exception as e:
        log.warning(f"Add pool_engine_ids column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "agent_tasks", "stream_ended", "INTEGER DEFAULT 0")
            _ensure_column(c, "agent_tasks", "self_reported", "INTEGER DEFAULT 0")
            db.commit()
        log.info("Added stream_ended/self_reported columns to agent_tasks")
    except Exception as e:
        log.warning(f"Add stream_ended/self_reported columns failed: {e}")
    try:
        _seed_official_scene_market_from_pipelines()
    except Exception as e:
        log.warning(f"Scene seed import failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "skill", "content_hash", "VARCHAR(256) DEFAULT ''")
            db.commit()
        log.info("Added content_hash column to skill")
    except Exception as e:
        log.warning(f"Add skill.content_hash column failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "issue", "created_by", "TEXT DEFAULT ''")
            db.commit()
        log.info("Added created_by column to issue")
    except Exception as e:
        log.warning(f"Add tasks.created_by column failed: {e}")
    try:
        import sys as _sys
        _is_test = any("pytest" in _mod for _mod in (_sys.modules.keys() if _sys.modules else []))
        if _is_test:
            log.info("Phase C5: skip drop issue_state in test mode")
        else:
            from src.kernel.mysql_compat import get_db_backend
            if get_db_backend() == "mysql":
                log.info("Phase C5: MySQL 请手动执行 DROP issue_state（数据核对后）")
            else:
                with db_lock:
                    c = db.cursor()
                    _tables = [r[0] for r in c.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='issue_state'").fetchall()]
                    if not _tables:
                        _is_dropped = True
                    else:
                        _orphan = c.execute(
                            runtime_mig.SELECT_ISSUE_STATE
                        ).fetchone()[0]
                        _mismatch = c.execute(
                            runtime_mig.SELECT_ISSUE_STATE__MIGRATE_TABLES
                        ).fetchone()[0]
                        if _orphan == 0 and _mismatch == 0:
                            c.execute(runtime_mig.DROP_ISSUE_STATE)
                            db.commit()
                            _is_dropped = True
                        else:
                            _is_dropped = False
                            log.warning(f"Phase C5: skip drop issue_state (orphan={_orphan}, mismatch={_mismatch})")
                if _is_dropped:
                    log.info("Phase C5: issue_state dropped（字段已收编进 issue 单表）")
            if _is_dropped:
                log.info("Phase C5: issue_state dropped（字段已收编进 issue 单表）")
    except Exception as e:
        log.warning(f"Phase C5 DROP issue_state failed: {e}")


def _rebuild_scene_market_unique():
    from src.kernel.mysql_compat import get_db_backend
    is_mysql = get_db_backend() == "mysql"

    with db_lock:
        c = db.cursor()

        if is_mysql:
            try:
                c.execute(
                    "SELECT INDEX_NAME FROM information_schema.statistics "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='scene_market' "
                    "AND NON_UNIQUE=0 GROUP BY INDEX_NAME "
                    "HAVING GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) = 'name,source,source_user_id'"
                )
                row = c.fetchone()
                if row:
                    old_idx = row[0]
                    c.execute(mgmt_mig.scene_market_drop_index(old_idx))
                    db.commit()
                    log.info(f"Scene market: dropped old unique index '{old_idx}'")
            except Exception as e:
                log.warning(f"Scene market: drop old unique index failed (may not exist): {e}")

            try:
                c.execute(
                    "SELECT COUNT(*) FROM information_schema.statistics "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='scene_market' "
                    "AND INDEX_NAME='uk_name_scope_user_repo' AND NON_UNIQUE=0"
                )
                if c.fetchone()[0] == 0:
                    c.execute(
                        mgmt_mig.ALTER_SCENE_MARKET__REBUILD_SCENE_MARKET_UNIQUE
                    )
                    db.commit()
                    log.info("Scene market: added new unique index uk_name_scope_user_repo (MySQL)")
            except Exception as e:
                log.warning(f"Scene market: add new unique index failed (may already exist): {e}")
        else:
            cols = [r[1] for r in c.execute("PRAGMA table_info(scene_market)").fetchall()]
            if "scope" not in cols:
                return

            indices = c.execute("PRAGMA index_list(scene_market)").fetchall()
            need_rebuild = True
            for idx_row in indices:
                idx_name = idx_row[1]
                is_unique = idx_row[2]
                if is_unique:
                    idx_cols = [r[2] for r in c.execute(f"PRAGMA index_info({idx_name})").fetchall()]
                    if set(idx_cols) == {"name", "scope", "source_user_id", "repo_key"}:
                        need_rebuild = False
                        break
            if not need_rebuild:
                return

            # 表重建：重命名旧表 → 建新表 → 按旧表实际列动态复制（缺列用新表默认值）
            # → 校验行数后删旧表；复制失败还原旧表，绝不丢数据。
            log.info("Scene market: rebuilding table for new UNIQUE constraint (SQLite)")
            _old_cols = [r[1] for r in c.execute("PRAGMA table_info(scene_market)").fetchall()]
            c.execute(mgmt_mig.ALTER_SCENE_MARKET)
            try:
                c.execute(_SCENE_MARKET_DDL)
                _new_cols = [r[1] for r in c.execute("PRAGMA table_info(scene_market)").fetchall()]
                _defaults = {
                    "cat_l1_id": "0", "cat_l2_id": "0", "dislike_count": "0",
                    "intro_override": "NULL", "preset_custom_fields": "'[]'",
                    "scope": "'official'", "repo_key": "''",
                    "created_by": "''", "updated_by": "''", "tags": "''",
                    "author": "''", "content_hash": "''", "obs_icon_key": "''",
                }
                _sel = []
                for _col in _new_cols:
                    if _col in _old_cols:
                        _sel.append(f'"{_col}"')
                    else:
                        _sel.append(_defaults.get(_col, "NULL"))
                _cols_sql = ", ".join(f'"{_x}"' for _x in _new_cols)
                c.execute(f"INSERT INTO scene_market ({_cols_sql}) "
                          f"SELECT {', '.join(_sel)} FROM scene_market_old")
                _old_n = int(c.execute("SELECT COUNT(*) FROM scene_market_old").fetchone()[0] or 0)
                _new_n = int(c.execute("SELECT COUNT(*) FROM scene_market").fetchone()[0] or 0)
                if _new_n != _old_n:
                    raise RuntimeError(
                        f"scene_market rebuild row mismatch: old={_old_n} new={_new_n}")
                c.execute("DROP TABLE scene_market_old")
            except Exception:
                # 还原旧表（复制中途失败时新表为空/不完整，旧表仍完整保留）
                try:
                    c.execute("DROP TABLE IF EXISTS scene_market")
                    c.execute("ALTER TABLE scene_market_old RENAME TO scene_market")
                except Exception as _restore_e:
                    log.warning(f"Scene market: restore old table failed: {_restore_e}")
                raise
            db.commit()
            log.info("Scene market: table rebuilt with new UNIQUE constraint (SQLite)")


def _scene_table_columns(c) -> set[str]:
    try:
        return {r[1] for r in c.execute("PRAGMA table_info(devops_pipeline_scene)").fetchall()}
    except Exception:
        return set()


def _cols_old_scene() -> bool:
    with db_lock:
        c = db.cursor()
        _cols = _scene_table_columns(c)
    return _cols and ("scope" in _cols or "user_id" in _cols)


def _strip_repo_prefix(scene_id: str) -> str:
    return scene_id[len("repo:"):] if scene_id.startswith("repo:") else scene_id


def _insert_repo_scene(c, scene_id: str, name: str, description: str, repo_key: str,
                       nodes_json: str, onboarding: str = "repo-onboarding"):
    try:
        c.execute(
            "INSERT OR IGNORE INTO devops_pipeline_scene_new (scene_id, name, description, repo_key, nodes_json, onboarding, is_active, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,1, datetime('now'), datetime('now'))",
            (scene_id, name, description, repo_key, nodes_json, onboarding))
    except Exception as _e:
        log.warning(f"Scene migrate: insert repo scene {scene_id}@{repo_key} failed: {_e}")


def _migrate_scene_table_to_repo_model():
    if not _cols_old_scene():
        return
    with db_lock:
        c = db.cursor()
        old_rows = c.execute(
            mgmt_mig.SELECT_DEVOPS_PIPELINE_SCENE__MIGRATE_SCENE_TABLE_TO_REPO).fetchall()
        repo_of_user = {}
        try:
            for ur in c.execute(mgmt_mig.SELECT_USER_REPOS).fetchall():
                repo_of_user.setdefault(ur[0], set()).add(ur[1])
        except Exception:
            pass
        c.execute("DROP TABLE IF EXISTS devops_pipeline_scene_new")
        c.execute("""
CREATE TABLE devops_pipeline_scene_new (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_id    TEXT NOT NULL,
    name        TEXT NOT NULL,
    description TEXT DEFAULT '',
    display_name TEXT DEFAULT '',
    repo_key    TEXT NOT NULL DEFAULT '',
    nodes_json  TEXT DEFAULT '[]',
    onboarding  TEXT DEFAULT 'repo-onboarding',
    is_active   INTEGER DEFAULT 1,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (scene_id, repo_key)
)""")
        _moved_repo = 0
        _moved_user = 0
        _dropped = 0
        for sid, name, desc, scope, rk, uid, nodes, onboarding, active in old_rows:
            nodes = nodes or "[]"
            onboarding = onboarding or "repo-onboarding"
            if scope == "repo":
                _insert_repo_scene(c, _strip_repo_prefix(sid), name, desc, rk or "", nodes, onboarding)
                _moved_repo += 1
            elif scope == "user":
                _rk_set = repo_of_user.get(uid) or set()
                if _rk_set:
                    for _rk in _rk_set:
                        _insert_repo_scene(c, _strip_repo_prefix(sid), name, desc, _rk, nodes, onboarding)
                    _moved_user += 1
                else:
                    _dropped += 1
            else:
                _dropped += 1
        c.execute(mgmt_mig.DROP_DEVOPS_PIPELINE_SCENE)
        c.execute("ALTER TABLE devops_pipeline_scene_new RENAME TO devops_pipeline_scene")
        db.commit()
        log.info(
            f"Scene table migrated to repo model: repo_in={_moved_repo} user_in={_moved_user} dropped={_dropped}")


def _seed_official_scene_market_from_pipelines():
    try:
        from src.domains.mgmt import public as _mgmt_public

        _pp = os.path.join(_CONFIG_DIR, "pipelines.json")
        n = _mgmt_public.seed_official_scene_market(_pp)
        if n:
            log.info(f"Seeded official scene market: {n}")
    except Exception as e:
        log.warning(f"Init scene market data failed: {e}")


def _backfill_scene_display_names():
    try:
        with db_lock:
            c = db.cursor()
            _cols = {r[1] for r in c.execute("PRAGMA table_info(devops_pipeline_scene)").fetchall()}
            if _cols and "display_name" not in _cols:
                c.execute(mgmt_mig.ALTER_DEVOPS_PIPELINE_SCENE)
                db.commit()
                log.info("Added display_name column to devops_pipeline_scene")
            _map = {}
            try:
                for r in c.execute(
                        mgmt_mig.SELECT_SCENE_MARKET__BACKFILL_SCENE_DISPLAY_NAMES):
                    _map[r[0]] = r[1]
            except Exception as _e:
                log.warning(f"_backfill_scene_display_names: read market failed: {_e}")
            _upd = 0
            for r in c.execute(
                    mgmt_mig.SELECT_DEVOPS_PIPELINE_SCENE__BACKFILL_SCENE_DISPLAY_NAMES):
                _row_id, _sid, _rname, _dn = r
                if _dn:
                    continue
                _target = _map.get(_sid)
                if _target and _target != _sid:
                    c.execute(mgmt_mig.UPDATE_DEVOPS_PIPELINE_SCENE__BACKFILL_SCENE_DISPLAY_NAMES, (_target, _row_id))
                    _upd += 1
            db.commit()
            if _upd:
                log.info(f"Backfilled {_upd} scene display_name from the scene market rows")
    except Exception as e:
        log.warning(f"Scene display_name backfill failed: {e}")



    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "autopilot_tasks", "agent_type", "TEXT NOT NULL DEFAULT 'issue'")
            _ensure_column(c, "autopilot_tasks", "instruction", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "autopilot_tasks", "skill_name", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "autopilot_tasks", "engine_runtime_ids", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "autopilot_tasks", "custom_fields", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "autopilot_tasks", "work_branch", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(c, "autopilot_executions", "agent_type", "TEXT DEFAULT ''")
            _ensure_column(c, "autopilot_executions", "findings_json", "MEDIUMTEXT DEFAULT ''")
            _ensure_column(c, "autopilot_executions", "notified", "INTEGER NOT NULL DEFAULT 0")
            db.commit()
            log.info("Autopilot v3.0 schema migration: agent_type/instruction/skill_name/findings_json/custom_fields/work_branch/notified ensured")
    except Exception as e:
        log.warning(f"Autopilot v3.0 schema migration failed: {e}")

    _migrate_add_org_id_columns()

    try:
        with db_lock:
            c = db.cursor()
            c.execute(runtime_mig.SELECT_META__BACKFILL_SCENE_DISPLAY_NAMES)
            if not c.fetchone():
                c.execute(mgmt_mig.UPDATE_GRAPE_ACCOUNTS)
                c.execute(runtime_mig.UPSERT_META__BACKFILL_SCENE_DISPLAY_NAMES)
                db.commit()
                log.info("Issue #343: token_version +1 applied (old JWTs invalidated)")
    except Exception as e:
        log.warning(f"Issue #343 token_version invalidation failed: {e}")

    try:
        with db_lock:
            c = db.cursor()
            c.execute(runtime_mig.SELECT_META__BACKFILL_SCENE_DISPLAY_NAMES_2)
            if not c.fetchone():
                c.execute(runtime_mig.UPDATE_CHAT_CONVERSATIONS__BACKFILL_SCENE_DISPLAY_NAMES)
                c.execute(runtime_mig.UPDATE_AGENT_TASKS)
                c.execute(runtime_mig.UPSERT_META__BACKFILL_SCENE_DISPLAY_NAMES_2)
                db.commit()
                log.info(runtime_mig.SQL_CHAT_CONVERSATIONS)
    except Exception as e:
        log.warning(f"Issue #344 token cleanup failed: {e}")


register_migration(
    version="202611150001",
    name="seed-agent-types-from-config",
    kind="safe",
    fn=_fn_seed_agent_types_from_config,
)

register_migration(
    version="202611150002",
    name="seed-event-action-filter-defaults",
    kind="safe",
    fn=_fn_seed_event_action_filter_once,
)

register_migration(
    version="202611280002",
    name="backfill-event-action-filter-defaults",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_backfill_event_action_filter_defaults,
    post_check=_postcheck_backfill_event_action_filter_defaults,
)


def _fn_user_credentials_kind_model() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "user_credentials", "kind", "TEXT NOT NULL DEFAULT ''",
                       allow_copy=True, strict=True)
        db.commit()
    from src.domains.mgmt.user.db import backfill_credential_kind
    backfill_credential_kind()


register_migration(
    version="202611170006",
    name="user-credentials-kind-model",
    kind="safe",
    fn=_fn_user_credentials_kind_model,
)


def _table_present(c, tbl: str) -> bool:
    if _mysql_backend():
        row = c.execute("SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema=DATABASE() AND table_name=?", (tbl,)).fetchone()
    else:
        row = c.execute("SELECT 1 FROM sqlite_master WHERE name=? "
                        "AND type IN ('table','view')", (tbl,)).fetchone()
    return bool(row)


def _uc_unique_key_columns(c) -> set:
    if _mysql_backend():
        try:
            rows = c.execute(mgmt_mig.SQL_USER_CREDENTIALS__UC_UNIQUE_KEY_COLUMNS).fetchall()
        except Exception:
            return set()
        by_key: dict = {}
        for r in rows:
            if str(r[1]) in ("0", "0.0"):
                by_key.setdefault(r[2], set()).add(str(r[4]))
        for cols in by_key.values():
            if {"user_id", "provider"} <= cols:
                return cols
        return set()
    for row in c.execute("PRAGMA index_list('user_credentials')").fetchall():
        name, unique = row[1], row[2]
        if not unique:
            continue
        info = c.execute(f"PRAGMA index_info('{name}')").fetchall()
        cols = {str(r[2]) for r in info}
        if {"user_id", "provider"} <= cols:
            return cols
    return set()


_UC_REBUILD_DDL = """CREATE TABLE user_credentials__uqkind (
    id VARCHAR(191) NOT NULL DEFAULT '',
    user_id VARCHAR(191) NOT NULL,
    provider VARCHAR(191) NOT NULL,
    kind VARCHAR(191) NOT NULL DEFAULT '',
    config_json MEDIUMTEXT NOT NULL,
    created_at VARCHAR(191) DEFAULT '',
    updated_at VARCHAR(191) DEFAULT '',
    PRIMARY KEY (user_id, provider, kind)
)"""

_UC_COPY_SQL = (mgmt_mig.INSERT_USER_CREDENTIALS)


_UC_TMP_TABLE = "user_credentials__uqkind"
_UC_BAK_TABLE = "user_credentials__old_backup"


def _uc_table_rows(c, table: str) -> int:
    if not _table_present(c, table):
        return -1
    return int(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _uc_plain_config(value) -> str:
    raw = "" if value is None else str(value)
    try:
        from src.domains.mgmt.auth.credential_crypto import decrypt as _dec
        return _dec(raw)
    except Exception:
        return raw


def _uc_has_column(c, table: str, column: str) -> bool:
    try:
        if _mysql_backend():
            row = c.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema=DATABASE() "
                "AND table_name=? AND column_name=?", (table, column)).fetchone()
            return bool(row)
        return any(str(r[1]) == column
                   for r in c.execute(f"PRAGMA table_info('{table}')").fetchall())
    except Exception:
        return False


def _uc_rows_by_key(c, table: str) -> dict:
    if not _table_present(c, table):
        return {}
    ts_col = "COALESCE(updated_at,'')" if _uc_has_column(c, table, "updated_at") else "''"
    rows = c.execute(
        f"SELECT user_id, provider, COALESCE(kind,''), config_json, {ts_col} "
        f"FROM {table}").fetchall()
    return {(str(r[0]), str(r[1]), str(r[2])): (_uc_plain_config(r[3]), str(r[4]))
            for r in rows}


def _uc_lost_keys(bak: dict, live: dict) -> list:
    lost = []
    for key, (_cfg_b, ts_b) in bak.items():
        hit = live.get(key)
        if hit is None:
            lost.append(key)
            continue
        if ts_b and ts_b > hit[1]:
            lost.append(key)
    return lost


def _uc_backfill_kind_rows() -> None:
    from src.domains.mgmt.user.db import backfill_credential_kind
    backfill_credential_kind()


def _uc_cleanup_gate_strict() -> None:
    if not _mysql_backend():
        return
    if os.environ.get("GRAPE_ALLOW_UNGUARDED_CLEANUP") == "1":
        return
    min_ver = get_min_code_version()
    self_ver = current_code_version()
    if not min_ver:
        raise RuntimeError(
            "202611170007 拒绝重建 user_credentials：meta.min_code_version 未设置。"
            "本迁移会在滚动窗口内把整张表换掉，旧实例写凭据会静默失败。"
            "请确认已停写/全集群已升级，再执行 "
            "`python3 scripts/set_min_code_version.py <目标版本>`；"
            "单机或测试环境可设 GRAPE_ALLOW_UNGUARDED_CLEANUP=1。")
    if not _version_ge(self_ver, min_ver):
        _hint = ""
        if self_ver.startswith("fp-"):
            _hint = ("；当前是无 .git 部署（fp- 内容指纹），与日期式 min_code_version 不可比。"
                     "请用 GRAPE_DEPLOY_VERSION 注入可比版本（镜像 build 时 ENV），"
                     "或把 min_code_version 写成目标代码 current_code_version() 的 fp- 原值")
        raise RuntimeError(
            f"202611170007 拒绝重建 user_credentials：本实例版本 {self_ver!r} < "
            f"meta.min_code_version {min_ver!r}（落后节点不执行破坏性 DDL）{_hint}")


def _fn_user_credentials_unique_kind() -> None:
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "user_credentials"):
            _leftover = {}
            for _t in (_UC_TMP_TABLE, _UC_BAK_TABLE):
                _n = _uc_table_rows(c, _t)
                if _n > 0:
                    _leftover[_t] = _n
            if _leftover:
                log.error(f"202611170007 半交换残留，需人工恢复: {_leftover}")
                raise RuntimeError(
                    f"202611170007 半交换残留：user_credentials 不存在，但 {_leftover} "
                    f"仍有数据（{_UC_BAK_TABLE}=旧表副本 / {_UC_TMP_TABLE}=新表副本）。"
                    "需人工核对后再恢复；不盖章、下次启动重试")
            for _t in (_UC_TMP_TABLE, _UC_BAK_TABLE):
                if _table_present(c, _t):
                    _destructive_ddl(c, f"DROP TABLE IF EXISTS {_t}", kind_hint="cleanup")
                    if _table_present(c, _t):
                        log.warning(f"202611170007: 空残留表 {_t} 未清理（下次启动重试）")
            return
        if not _is_base_table(c, "user_credentials"):
            raise _NonOwnerObject(
                "user_credentials: 当前库中是视图（非 owner 域库），扩主键必须由 owner "
                "库执行；本库永不盖章，列形态靠 owner 库迁移后重建视图保证")
        cols = _uc_unique_key_columns(c)
        if "kind" in cols:
            _live = _uc_table_rows(c, "user_credentials")
            _bak = _uc_table_rows(c, _UC_BAK_TABLE)
            _tmp = _uc_table_rows(c, _UC_TMP_TABLE)
            if _tmp > 0:
                raise RuntimeError(
                    f"202611170007 中断残留：{_UC_TMP_TABLE} 尚有 {_tmp} 行而存活表已扩键，"
                    "两次搬迁结果冲突，需人工核对（不盖章）")
            _lost = _uc_lost_keys(_uc_rows_by_key(c, _UC_BAK_TABLE),
                                  _uc_rows_by_key(c, "user_credentials"))
            if _lost:
                log.error(f"202611170007 备份表有存活表没有的行，需人工回收: {len(_lost)} 行")
                raise RuntimeError(
                    f"202611170007 备份表存在存活表没有的行：live={_live} backup={_bak}，"
                    f"丢失 {len(_lost)} 行（如 {sorted(_lost)[:3]}）。"
                    "交换窗口内可能有写入只落旧表，备份表保留待人工回收（不盖章）")
            for _t in (_UC_TMP_TABLE, _UC_BAK_TABLE):
                if _table_present(c, _t):
                    try:
                        if _destructive_ddl(c, f"DROP TABLE {_t}", kind_hint="cleanup"):
                            log.info(f"202611170007: 清理残留表 {_t}")
                    except Exception as _e:
                        log.warning(f"202611170007: 残留表 {_t} 未清理（数据安全）: {_e}")
            _uc_backfill_kind_rows()
            return
        _uc_cleanup_gate_strict()
        _tmp_rows = _uc_table_rows(c, _UC_TMP_TABLE)
        if _tmp_rows > 0:
            log.warning(f"202611170007: 丢弃上次中断留下的中转表 {_UC_TMP_TABLE}"
                        f"（{_tmp_rows} 行，派生数据，将重新搬数）")
        if _table_present(c, _UC_TMP_TABLE):
            if not _destructive_ddl(c, f"DROP TABLE {_UC_TMP_TABLE}", kind_hint="cleanup"):
                raise RuntimeError("202611170007 被 cleanup 门槛拦截（不盖章，下版本重试）")
        c.execute(_UC_REBUILD_DDL)
        c.execute(_UC_COPY_SQL)
        _n_old = _uc_table_rows(c, "user_credentials")
        _n_new = _uc_table_rows(c, _UC_TMP_TABLE)
        if _n_old != _n_new:
            raise RuntimeError(
                f"202611170007 搬数不守恒 old={_n_old} new={_n_new}（不盖章，下次重试）")
        if _mysql_backend():
            if not _destructive_ddl(
                    c, mgmt_mig.SQL_USER_CREDENTIALS, kind_hint="cleanup"):
                raise RuntimeError("202611170007 被 cleanup 门槛拦截（不盖章，下版本重试）")
        else:
            for _src, _dst in (("user_credentials", _UC_BAK_TABLE),
                               (_UC_TMP_TABLE, "user_credentials")):
                if not _destructive_ddl(c, f"ALTER TABLE {_src} RENAME TO {_dst}",
                                        kind_hint="cleanup"):
                    raise RuntimeError("202611170007 被 cleanup 门槛拦截（不盖章）")
                if _table_present(c, _src) or not _table_present(c, _dst):
                    log.error(f"202611170007 交换未生效，半交换态: {_src} → {_dst}")
                    raise RuntimeError(
                        f"202611170007 交换未完成：{_src} → {_dst} 未生效（半交换态，"
                        "下次启动按残留验收处理，不盖章）")
        db.commit()
        _post_cols = _uc_unique_key_columns(c)
        if "kind" not in _post_cols:
            raise RuntimeError(
                f"202611170007 交换后主键仍不含 kind（唯一键列={sorted(_post_cols) or '无'}）："
                "RENAME 未生效，需人工核对（不盖章、下次启动重试）")
        log.info("migration 202611170007: user_credentials 主键扩为 "
                 "(user_id, provider, kind)")
        _bak_rows = _uc_table_rows(c, _UC_BAK_TABLE)
        _lost_after = _uc_lost_keys(_uc_rows_by_key(c, _UC_BAK_TABLE),
                                    _uc_rows_by_key(c, "user_credentials"))
        if _lost_after:
            log.error(f"202611170007 交换窗口丢写 {len(_lost_after)} 行，备份表已保留")
            raise RuntimeError(
                f"202611170007 交换窗口内有写入落在旧表：备份 {_bak_rows} 行 / 搬数 "
                f"{_n_old} 行，丢失 {len(_lost_after)} 行"
                f"（如 {sorted(_lost_after)[:3]}）。"
                f"备份表 {_UC_BAK_TABLE} 已保留待人工回收（不盖章）")
        try:
            if not _destructive_ddl(c, f"DROP TABLE {_UC_BAK_TABLE}", kind_hint="cleanup"):
                raise RuntimeError("cleanup 门槛拦截")
            db.commit()
        except Exception as _e:
            log.warning(f"202611170007: 备份表 {_UC_BAK_TABLE} 未删除"
                        f"（{_n_old} 行，数据安全，可手工清理）: {_e}")
    _uc_backfill_kind_rows()


register_migration(
    version="202611170007",
    name="user-credentials-unique-kind",
    kind="cleanup",
    fn=_fn_user_credentials_unique_kind,
)


def _fn_user_credentials_kind_backfill() -> None:
    with db_lock:
        c = db.cursor()
        _present = _table_present(c, "user_credentials")
        _is_base = _is_base_table(c, "user_credentials") if _present else True
        _cols = _uc_unique_key_columns(c) if (_present and _is_base) else set()
    if not _present:
        return
    if not _is_base:
        raise _NonOwnerObject(
            "user_credentials: 当前库中是视图（非 owner 域库），回填归位必须由 owner 库执行")
    if "kind" not in _cols:
        raise RuntimeError(
            "202611170008 跳过：user_credentials 唯一键仍不含 kind（007 未完成）。"
            "补归位行会撞旧两列 UNIQUE(user_id, provider)，不执行、不盖章，"
            "等 007 扩键后的下次启动重试")
    _uc_backfill_kind_rows()


def _fn_chat_conversations_status_index() -> None:
    conn = _migration_conn("runtime")
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        present = _table_present(c, "chat_conversations")
        is_base = _is_base_table(c, "chat_conversations") if present else True
    if not present:
        raise _NonOwnerObject(
            "chat_conversations 不在本库（非 owner 域），状态索引由 runtime 库建")
    if not is_base:
        raise _NonOwnerObject(
            "chat_conversations 在本库是视图（非 owner 域），状态索引由 runtime 库建")
    _c2 = conn.cursor()
    if _mysql_backend():
        try:
            _c2.execute("CREATE INDEX idx_chat_conv_status ON chat_conversations(status(191))")
        except Exception as e:
            if "1061" not in str(e) and "already exists" not in str(e).lower():
                raise
    else:
        _c2.execute("CREATE INDEX IF NOT EXISTS idx_chat_conv_status ON chat_conversations(status)")
    conn.commit()


register_migration(
    version="202611220001",
    name="chat-conversations-status-index",
    kind="safe",
    fn=_fn_chat_conversations_status_index,
)

register_migration(
    version="202611170008",
    name="user-credentials-kind-backfill-after-widen",
    kind="backfill",
    fn=_fn_user_credentials_kind_backfill,
)


def _fn_add_events_failed_node() -> None:
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "events", "failed_node", "TEXT DEFAULT ''")
            db.commit()
            log.info("Added events.failed_node column (Issue #2432)")
    except Exception as e:
        log.warning(f"Add events.failed_node column failed (Issue #2432): {e}")


register_migration(
    version="202611160020",
    name="issue2432-events-failed-node-column",
    kind="safe",
    fn=_fn_add_events_failed_node,
)


def _fn_add_events_failure_info() -> None:
    from src.kernel.session_manager import db as _db
    conn = _migration_conn("runtime", default=_db)
    c = conn.cursor()
    _ensure_column(c, "events", "failure_info", "TEXT DEFAULT ''",
                   allow_copy=True, strict=True, force=True)
    conn.commit()
    log.info("Added events.failure_info column (Issue #3433)")


def _fn_rename_comment_dispatch_guard() -> None:
    from src.kernel.session_manager import db as _db
    from src.kernel.ddl_safety import table_exists as _table_exists
    conn = _migration_conn("runtime", default=_db)
    c = conn.cursor()
    old, new = "comment_dispatch_guard", "grape_t_comment_dispatch_guard"
    if _table_exists(c, old) and not _table_exists(c, new):
        c.execute(f"ALTER TABLE {old} RENAME TO {new}")
        log.info(f"Renamed table {old} -> {new} (Issue #4088 / architecture rule A6)")
    conn.commit()


register_migration(
    version="202611240013",
    name="issue3433-events-failure-info-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_add_events_failure_info,
)


register_migration(
    version="202611240014",
    name="rename-comment-dispatch-guard-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_rename_comment_dispatch_guard,
)


def _fn_create_comment_dispatch_guard_table() -> None:
    from src.kernel.session_manager import db as _db
    conn = _migration_conn("runtime", default=_db)
    c = conn.cursor()
    c.execute("""
CREATE TABLE IF NOT EXISTS grape_t_comment_dispatch_guard (
    repo_key    TEXT NOT NULL,
    agent_type  TEXT NOT NULL,
    comment_id  TEXT NOT NULL,
    event_seq   INTEGER NOT NULL DEFAULT 0,
    task_id     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (repo_key, agent_type, comment_id)
)""")
    conn.commit()
    log.info("Ensured table grape_t_comment_dispatch_guard (Issue #4088)")


register_migration(
    version="202611240015",
    name="create-comment-dispatch-guard-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_create_comment_dispatch_guard_table,
)



def _fn_create_platform_object_tables() -> None:
    from src.api.platform_object_ddl import iter_statements
    from src.kernel.config import log
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db, db_lock

    backend = get_db_backend()
    with db_lock:
        c = db.cursor()
        for stmt in iter_statements():
            _tbl = ""
            _low = stmt.lower()
            _i = _low.find("create table")
            if _i >= 0:
                _rest = stmt[_i + len("create table"):].strip()
                if _rest.lower().startswith("if not exists"):
                    _rest = _rest[len("if not exists"):].strip()
                _tbl = _rest.split("(")[0].split()[0].replace(chr(34), "").replace(chr(39), "").replace("`", "") if _rest else ""
            if _tbl and _owned_skip(_tbl, "D109 create table"):
                continue
            c.execute(stmt)

        if not _owned_skip("grape_t_repo_credentials", "ensure column"):
            cols = {r[1] for r in c.execute("PRAGMA table_info(grape_t_repo_credentials)").fetchall()}
            if cols:
                decl_text = "VARCHAR(32) NOT NULL DEFAULT ''" if backend == "mysql" else "TEXT NOT NULL DEFAULT ''"
                for col, decl in (("created_at", decl_text), ("derived_from", decl_text)):
                    if col not in cols:
                        c.execute(f"ALTER TABLE grape_t_repo_credentials ADD COLUMN {col} {decl}")
        db.commit()


register_migration(
    version="202611170030",
    name="create-platform-object-tables",
    kind="safe",
    fn=_fn_create_platform_object_tables,
)


def _fn_merge_credential_caps_into_platforms() -> None:
    from src.kernel.config import log
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db, db_lock

    backend = get_db_backend()
    text_decl = "VARCHAR(64) NOT NULL DEFAULT ''" if backend == "mysql" else "TEXT NOT NULL DEFAULT ''"
    cols = {"pat_create_url": text_decl, "token_storage_field": text_decl,
            "webhook_token_field": text_decl, "bot_username": text_decl,
            "owner_fallback": "INTEGER NOT NULL DEFAULT 0"}
    with db_lock:
        c = db.cursor()
        if backend == "mysql":
            have = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = DATABASE() AND table_name = 'grape_t_repo_platforms'"
            ).fetchall()}
            exists = c.execute(
                "SELECT COUNT(*) FROM information_schema.tables"
                " WHERE table_schema = DATABASE() AND table_name = 'grape_t_repo_credential_caps'"
            ).fetchone()
            caps_exists = bool(exists and exists[0])
        else:
            have = {r[1] for r in c.execute("PRAGMA table_info(grape_t_repo_platforms)").fetchall()}
            caps_exists = bool(c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='grape_t_repo_credential_caps'"
            ).fetchone())
        for col, decl in cols.items():
            if col not in have:
                c.execute(f"ALTER TABLE grape_t_repo_platforms ADD COLUMN {col} {decl}")
        if caps_exists:
            rows = c.execute(
                "SELECT provider, pat_create_url, token_storage_field, webhook_token_field,"
                " bot_username, owner_fallback FROM grape_t_repo_credential_caps"
            ).fetchall()
            for provider, pat, tok, wh, bot, owner in rows:
                c.execute(
                    "UPDATE grape_t_repo_platforms SET pat_create_url = ?, token_storage_field = ?,"
                    " webhook_token_field = ?, bot_username = ?, owner_fallback = ? WHERE provider = ?",
                    (pat or "", tok or "", wh or "", bot or "", int(owner or 0), provider),
                )
            if not _destructive_ddl(c, "DROP TABLE IF EXISTS grape_t_repo_credential_caps",
                                    version="202611170031"):
                db.commit()
                raise RuntimeError("202611170031 删凭据能力表被 min_code_version 门槛拦截，下次启动重试")
            log.info("202611170031 凭据能力字段已并入 grape_t_repo_platforms，并删除 grape_t_repo_credential_caps")
        db.commit()
        _missing, _caps_still = [], False
        if backend == "mysql":
            _have = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = DATABASE() AND table_name = 'grape_t_repo_platforms'"
            ).fetchall()}
            _missing = [col for col in cols if col not in _have]
            _caps_still = bool(c.execute(
                "SELECT COUNT(*) FROM information_schema.tables"
                " WHERE table_schema = DATABASE() AND table_name = 'grape_t_repo_credential_caps'"
            ).fetchone()[0])
        else:
            _have = {r[1] for r in c.execute("PRAGMA table_info(grape_t_repo_platforms)").fetchall()}
            _missing = [col for col in cols if col not in _have]
            _caps_still = bool(c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='grape_t_repo_credential_caps'"
            ).fetchone())
        if _missing or _caps_still:
            raise RuntimeError(
                f"202611170031 复检未通过（缺列={_missing}，caps 表仍在={_caps_still}）——"
                f"DDL 未真正生效，拒绝盖章，下次启动重试")


register_migration(
    version="202611170031",
    name="merge-credential-caps-into-platforms",
    kind="cleanup",
    fn=_fn_merge_credential_caps_into_platforms,
)



def _fn_drop_channel_link_relation_column() -> None:
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db, db_lock

    backend = get_db_backend()
    with db_lock:
        c = db.cursor()
        if backend == "mysql":
            cols = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = DATABASE() AND table_name = 'grape_t_channel_repo_link'"
            ).fetchall()}
        else:
            cols = {r[1] for r in c.execute("PRAGMA table_info(grape_t_channel_repo_link)").fetchall()}
        if "relation" not in cols:
            db.commit()
            return
        if not _destructive_ddl(c, "ALTER TABLE grape_t_channel_repo_link DROP COLUMN relation",
                                version="202611170032"):
            db.commit()
            raise RuntimeError("202611170032 删 relation 列被 min_code_version 门槛拦截，下次启动重试")
        db.commit()
        if backend == "mysql":
            cols_after = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = DATABASE() AND table_name = 'grape_t_channel_repo_link'"
            ).fetchall()}
        else:
            cols_after = {r[1] for r in c.execute("PRAGMA table_info(grape_t_channel_repo_link)").fetchall()}
        if "relation" in cols_after:
            raise RuntimeError("202611170032 relation 列仍在（DROP 未实际生效，拒绝盖章）")
        log.info("202611170032 已删除 grape_t_channel_repo_link.relation（配对即授权，档位退役）")


register_migration(
    version="202611170032",
    name="drop-channel-link-relation-column",
    kind="cleanup",
    fn=_fn_drop_channel_link_relation_column,
)



from src.domains.mgmt.migrations.drop_same_domain_links import MIGRATION as _M_DROP_SAME_DOMAIN

register_migration(**_M_DROP_SAME_DOMAIN)




_BOT_PLATFORM_COLUMNS = (
    ("bot_token_enc", "TEXT NOT NULL DEFAULT ''", "VARCHAR(2048) NOT NULL DEFAULT ''"),
    ("bot_token_status", "TEXT NOT NULL DEFAULT 'unknown'", "VARCHAR(16) NOT NULL DEFAULT 'unknown'"),
    ("bot_checked_at", "TEXT NOT NULL DEFAULT ''", "VARCHAR(32) NOT NULL DEFAULT ''"),
)


def _fn_add_platform_bot_columns() -> None:
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db, db_lock

    backend = get_db_backend()
    with db_lock:
        c = db.cursor()
        cols = {row[1] for row in c.execute("PRAGMA table_info(grape_t_repo_platforms)").fetchall()}
        if not cols:
            log.info("202611170034 grape_t_repo_platforms 不存在，跳过补列")
            return
        added = []
        for name, sqlite_decl, mysql_decl in _BOT_PLATFORM_COLUMNS:
            if name in cols:
                continue
            c.execute(f"ALTER TABLE grape_t_repo_platforms ADD COLUMN {name} "
                      f"{mysql_decl if backend == 'mysql' else sqlite_decl}")
            added.append(name)
        db.commit()
    log.info(f"202611170034 平台 bot 列已就绪（本轮新增 {added or '无'}）")


register_migration(
    version="202611170034",
    name="add-platform-bot-columns",
    kind="safe",
    fn=_fn_add_platform_bot_columns,
)


def _fn_strip_org_analysis_reserved_fields() -> None:
    _names = {"GRAPE_MANAGED_BY", "GRAPE_ORG_ID", "GRAPE_ANALYSIS_MODE"}
    from src.kernel.mysql_compat import get_db_backend

    with db_lock:
        c = db.cursor()
        if get_db_backend() == "mysql":
            _tbl = c.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema=DATABASE() AND table_name='autopilot_tasks'"
            ).fetchone()
        else:
            _tbl = c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='autopilot_tasks'"
            ).fetchone()
        if not _tbl:
            log.info("202611201700 autopilot_tasks 不存在，跳过")
            return
        rows = c.execute(
            "SELECT id, custom_fields FROM autopilot_tasks "
            "WHERE custom_fields LIKE '%GRAPE%'"
        ).fetchall()
        changed = 0
        for _task_id, _raw in rows:
            try:
                fields = json.loads(_raw or "[]")
            except Exception:
                continue
            if not isinstance(fields, list):
                continue
            cleaned = [
                f for f in fields
                if not (isinstance(f, dict)
                        and str(f.get("name") or "").strip() in _names)
            ]
            if len(cleaned) == len(fields):
                continue
            c.execute(
                "UPDATE autopilot_tasks SET custom_fields=? WHERE id=?",
                (json.dumps(cleaned, ensure_ascii=False) if cleaned else "", _task_id),
            )
            changed += 1
        db.commit()
    if changed:
        log.info(f"202611201700 已清理 {changed} 个自动化任务的保留 custom_fields")


register_migration(
    version="202611201700",
    name="strip-org-analysis-reserved-custom-fields",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_strip_org_analysis_reserved_fields,
)


def _fn_seed_platform_bot() -> None:
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db, db_lock

    _alias = {"gitcode": ("gitcode_api_token", "global_bot_gitcode_token"),
              "github": ("github_bot_token", "global_bot_github_token")}
    with db_lock:
        c = db.cursor()
        rows = c.execute("SELECT provider, bot_username, bot_token_enc "
                         "FROM grape_t_repo_platforms").fetchall()
        if not rows:
            log.info("202611170035 平台表为空，跳过 bot 播种")
            return
        has_bot_table = False
        try:
            if get_db_backend() == "mysql":
                has_bot_table = bool(c.execute(
                    "SELECT table_name FROM information_schema.tables"
                    " WHERE table_schema = DATABASE() AND table_name = 'grape_t_bot_accounts'"
                ).fetchone())
            else:
                has_bot_table = bool(c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='grape_t_bot_accounts'"
                ).fetchone())
        except Exception as _e:
            log.warning(f"202611170035 探测 bot_accounts 失败（按不存在处理）: {_e}")
        filled = []
        for provider, username, token_enc in rows:
            _new_username, _new_token = username or "", token_enc or ""
            if not _new_token:
                meta_keys = [f"global_bot_{provider}_token", *_alias.get(provider, ())]
                for key in meta_keys:
                    row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                    if row and row[0]:
                        _new_token = row[0]
                        break
            if not _new_token and has_bot_table:
                row = c.execute(
                    "SELECT token_enc FROM grape_t_bot_accounts "
                    "WHERE provider=? AND is_default=1 AND token_enc!='' LIMIT 1", (provider,)
                ).fetchone()
                if row and row[0]:
                    _new_token = row[0]
            if not _new_username:
                for key in (f"global_bot_{provider}_username",):
                    row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                    if row and row[0]:
                        _new_username = row[0]
                        break
            if not _new_username and has_bot_table:
                row = c.execute(
                    "SELECT username FROM grape_t_bot_accounts "
                    "WHERE provider=? ORDER BY is_default DESC, created_at ASC LIMIT 1", (provider,)
                ).fetchone()
                if row and row[0]:
                    _new_username = row[0]
            if (_new_username, _new_token) != (username or "", token_enc or ""):
                c.execute("UPDATE grape_t_repo_platforms SET bot_username=?, bot_token_enc=?, "
                          "updated_at=datetime('now') WHERE provider=?",
                          (_new_username, _new_token, provider))
                filled.append(provider)
        c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('bot_platform_migrated', '1')")
        db.commit()
    log.info(f"202611170035 平台 bot 播种完成（本轮写入 {filled or '无'}）")


register_migration(
    version="202611170035",
    name="seed-platform-bot-from-meta",
    kind="backfill",
    fn=_fn_seed_platform_bot,
)


def _fn_widen_repo_credential_derived_from() -> None:
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db, db_lock

    if get_db_backend() != "mysql":
        return
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns"
            " WHERE table_schema = DATABASE() AND table_name = 'grape_t_repo_credentials'"
            " AND column_name = 'derived_from'"
        ).fetchone()
        if not row:
            return
        width = int(row[0] or 0)
        if width >= 36:
            return
        _destructive_ddl(c, "ALTER TABLE grape_t_repo_credentials MODIFY COLUMN derived_from "
                  "VARCHAR(36) NOT NULL DEFAULT '')", kind_hint="cleanup")
        db.commit()
    log.info(f"202611170036 derived_from 列宽 {width} → 36")


register_migration(
    version="202611170036",
    name="widen-repo-credential-derived-from",
    kind="backfill",
    fn=_fn_widen_repo_credential_derived_from,
)




from src.domains.mgmt.migrations.seed_platform_bot_from_file import MIGRATION as _M_SEED_BOT

register_migration(**_M_SEED_BOT)



def _fn_drop_bot_accounts_table() -> None:
    import json as _json
    import os as _os
    import time as _time

    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.session_manager import db, db_lock

    table = "grape_t_bot_accounts"
    data_dir = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), "..", "..", "data"))

    with db_lock:
        c = db.cursor()
        try:
            c.execute(f"SELECT * FROM {table}")
            rows = c.fetchall()
            cols = [d[0] for d in (c.description or [])]
        except Exception:
            log.info(f"202611170038 {table} 不存在，跳过")
            return

        payload = {
            "table": table,
            "exported_at": _time.strftime("%Y-%m-%d %H:%M:%S"),
            "backend": get_db_backend(),
            "columns": cols,
            "rows": [dict(zip(cols, r)) for r in rows],
        }
        _os.makedirs(data_dir, exist_ok=True)
        path = _os.path.join(data_dir, f"bot_accounts-backup-{_time.strftime('%Y%m%d-%H%M%S')}.json")
        try:
            with open(path, "w", encoding="utf-8") as f:
                _json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.error(f"202611170038 导出失败，拒绝 DROP {table}: {e}")
            return

        _destructive_ddl(c, f"DROP TABLE {table}", kind_hint="cleanup")
        log.info(f"202611170038 已导出 {len(rows)} 行到 {path} 并删除 {table}")


register_migration(
    version="202611170038",
    name="drop-bot-accounts-table",
    kind="cleanup",
    fn=_fn_drop_bot_accounts_table,
)



from src.domains.mgmt.migrations.encrypt_platform_bot_tokens import MIGRATION as _M_ENCRYPT_BOT

register_migration(**_M_ENCRYPT_BOT)

from src.domains.mgmt.migrations.encrypt_managed_repo_secrets import (
    MIGRATION as _M_ENCRYPT_REPO_SECRETS,
)

register_migration(**_M_ENCRYPT_REPO_SECRETS)

from src.domains.mgmt.migrations.encrypt_plugin_credential_vault import (
    MIGRATION as _M_ENCRYPT_PLUGIN_VAULT,
)

register_migration(**_M_ENCRYPT_PLUGIN_VAULT)

from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
    MIGRATION as _M_SCRUB_RETIRED_SECRETS,
)
from src.domains.runtime.migrations.encrypt_session_repo_tokens import (
    MIGRATION as _M_ENCRYPT_SESSION_TOKENS,
)

register_migration(**_M_SCRUB_RETIRED_SECRETS)
register_migration(**_M_ENCRYPT_SESSION_TOKENS)



def _fn_retire_vcs_platforms_hidden() -> None:
    import json as _json

    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        try:
            row = c.execute("SELECT value FROM meta WHERE key='vcs_platforms_hidden'").fetchone()
        except Exception:
            log.info("202611170040 meta 表不可用，跳过")
            return
        raw = (row[0] if row else "") or ""
        providers: list[str] = []
        if raw:
            try:
                data = _json.loads(raw)
                if isinstance(data, list):
                    providers = [str(x).strip() for x in data if str(x).strip()]
            except Exception:
                log.warning(f"202611170040 vcs_platforms_hidden 解析失败，按空名单处理: {raw[:80]}")
        moved = []
        for prov in providers:
            try:
                res = c.execute("UPDATE grape_t_repo_platforms SET enabled=0, "
                                "updated_at=datetime('now') WHERE provider=?", (prov,))
                if getattr(res, "rowcount", 0):
                    moved.append(prov)
            except Exception as e:
                log.warning(f"202611170040 写平台行失败 provider={prov}: {e}")
        try:
            c.execute("DELETE FROM meta WHERE key='vcs_platforms_hidden'")
        except Exception as e:
            log.warning(f"202611170040 删除 meta 键失败: {e}")
        db.commit()
    from src.kernel.persistence.repositories_platform_object import DEFAULT_HIDDEN_PLATFORMS

    defaulted = []
    with db_lock:
        c = db.cursor()
        for prov in sorted(DEFAULT_HIDDEN_PLATFORMS):
            try:
                res = c.execute("UPDATE grape_t_repo_platforms SET enabled=0, "
                                "updated_at=datetime('now') WHERE provider=? AND enabled=1", (prov,))
                if getattr(res, "rowcount", 0):
                    defaulted.append(prov)
            except Exception as e:
                log.warning(f"202611170040 应用默认不展示失败 provider={prov}: {e}")
        db.commit()
    log.info(f"202611170040 隐藏名单已退役（写入 enabled=0 的平台：{moved or '无'}；"
             f"初始化默认不展示：{defaulted or '无（已为默认值）'}）")


def _fn_ensure_platform_object_tables() -> None:
    _fn_create_platform_object_tables()


register_migration(
    version="202611170041",
    name="ensure-platform-object-tables",
    kind="safe",
    fn=_fn_ensure_platform_object_tables,
)


def _fn_audit_logs_operator_id_widen() -> None:
    from src.kernel.mysql_compat import get_db_backend
    if get_db_backend() != "mysql":
        return
    from src.kernel.session_manager import db
    c = db.cursor()
    c.execute(
        "SELECT DATA_TYPE FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='audit_logs' "
        "AND COLUMN_NAME='operator_id'")
    row = c.fetchone()
    if row and row[0] in ("int", "bigint", "smallint", "tinyint", "mediumint"):
        c.execute(
            "ALTER TABLE audit_logs MODIFY operator_id "
            "VARCHAR(36) NOT NULL DEFAULT '0'")
        db.commit()
        log.info("[migration 202611170042] audit_logs.operator_id "
                 "INTEGER -> VARCHAR(36) widened")
    c.execute(
        "SELECT DATA_TYPE FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='audit_logs' "
        "AND COLUMN_NAME='operator_id'")
    row = c.fetchone()
    if not row:
        raise RuntimeError(
            "202611170042: audit_logs.operator_id missing after widen — "
            "refuse to stamp")
    if row[0] in ("int", "bigint", "smallint", "tinyint", "mediumint"):
        raise RuntimeError(
            "202611170042: audit_logs.operator_id still integer after widen — "
            "refuse to stamp")


def _fn_runtime_cred_type_platform(conn=None):
    conn = conn if conn is not None else db
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        _present = _table_present(c, "runtime_credentials")
        if not _present or not _is_base_table(c, "runtime_credentials"):
            raise _NonOwnerObject(
                "runtime_credentials 不在本库（非 owner 域），cred_type/platform 由 runtime 库补")
        _want = ("cred_type", "platform")
        before = {r[1] for r in c.execute("PRAGMA table_info(runtime_credentials)").fetchall()}
        for col, ddl in (("cred_type", "VARCHAR(32) NOT NULL DEFAULT 'worker'"),
                         ("platform", "VARCHAR(32) NOT NULL DEFAULT ''")):
            _ensure_column(c, "runtime_credentials", col, ddl, strict=True)
        after = {r[1] for r in c.execute("PRAGMA table_info(runtime_credentials)").fetchall()}
        conn.commit()
        added = [k for k in _want if k not in before and k in after]
        if added:
            log.info("[migration 202611170045] runtime_credentials 补列: "
                     + ", ".join(added))


register_migration(
    version="202611170042",
    name="audit-logs-operator-id-text",
    kind="safe",
    fn=_fn_audit_logs_operator_id_widen,
)

register_migration(
    version="202611170045",
    name="runtime-credentials-cred-type-platform",
    kind="safe",
    fn=_fn_runtime_cred_type_platform,
)

register_migration(
    version="202611170040",
    name="retire-vcs-platforms-hidden",
    kind="backfill",
    fn=_fn_retire_vcs_platforms_hidden,
)
def _fn_migrate_env_extra_encryption_2423() -> None:
    from src.domains.runtime.engine.service import _fn_migrate_env_extra_encryption
    _fn_migrate_env_extra_encryption()


register_migration(
    version="202611220003",
    name="issue2423-env-extra-encrypt-backfill",
    kind="backfill",
    fn=_fn_migrate_env_extra_encryption_2423,
)


def _fn_create_ov_credential_cells_2423() -> None:
    from src.domains.mgmt.auth.credential_cell import (
        OV_CREDENTIAL_CELLS_DDL, OV_CREDENTIAL_REVOCATIONS_DDL)
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.execute(OV_CREDENTIAL_CELLS_DDL)
        db.execute(OV_CREDENTIAL_REVOCATIONS_DDL)
        db.execute(_PLUGIN_CREDENTIAL_VAULT_DDL)
        db.commit()


register_migration(
    version="202611220004",
    name="issue2423-create-ov-credential-cells",
    kind="safe",
    fn=_fn_create_ov_credential_cells_2423,
)


def _fn_create_plugin_tables_b1() -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        for ddl in (_PLUGIN_TABLE_DDL, _PLUGIN_REGISTRY_DDL, _PLUGIN_SKILL_DDL,
                    _PLUGIN_LIKES_DDL, _PLUGIN_CATEGORY_DDL,
                    _PLUGIN_CERTIFICATION_AUDIT_DDL, _PLUGIN_CONFIG_OVERLAYS_DDL):
            db.execute(ddl)
        db.commit()


_PLUGIN_DEFAULT_CATEGORIES = [
    ("开发工具", "dev-tools", "🛠️", 1),
    ("部署运维", "deploy-ops", "🚀", 2),
    ("测试验证", "testing", "🧪", 3),
    ("数据处理", "data-processing", "📊", 4),
    ("协作沟通", "collaboration", "💬", 5),
    ("其他", "other", "📌", 99),
]




def _fn_plugin_category_seed_b1() -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for name, slug, icon, order_num in _PLUGIN_DEFAULT_CATEGORIES:
            c.execute(
                "INSERT OR IGNORE INTO grape_t_plugin_category (name, slug, icon, order_num, is_active) "
                "VALUES (?,?,?,?,1)",
                (name, slug, icon, order_num),
            )
        db.commit()


def _fn_plugin_tables_and_seed_b1() -> None:
    _fn_create_plugin_tables_b1()
    _fn_plugin_category_seed_b1()


register_migration(
    version="202611220002",
    name="plugin-create-seven-tables-b1",
    kind="safe",
    fn=_fn_plugin_tables_and_seed_b1,
)


register_migration(
    version="202611200005",
    name="plugin-market-category-seed-b1",
    kind="safe",
    fn=_fn_plugin_category_seed_b1,
)


def _fn_agent_runtimes_desired_plugins_1089() -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        try:
            cols = {r[1] for r in db.execute("PRAGMA table_info(agent_runtimes)").fetchall()}
        except Exception:
            cols = set()
        if "desired_plugins" not in cols:
            db.execute("ALTER TABLE agent_runtimes ADD COLUMN desired_plugins TEXT DEFAULT '[]'")
        db.commit()


_ISSUE_646_UID_COLUMNS = (
    ("agent_runtimes", "engine_uid", "VARCHAR(36) DEFAULT NULL"),
    ("agent_runtimes", "credential_uid", "VARCHAR(36) DEFAULT NULL"),
    ("runtime_credentials", "credential_uid", "VARCHAR(36) DEFAULT NULL"),
    ("agent_type_runtime_pool", "engine_uid", "VARCHAR(36) DEFAULT NULL"),
    ("engine_capabilities", "engine_uid", "VARCHAR(36) DEFAULT NULL"),
    ("agent_tasks", "engine_uid", "VARCHAR(36) DEFAULT NULL"),
    ("agent_tasks", "engine_name_snapshot", "TEXT DEFAULT ''"),
    ("agent_tasks", "pool_engine_uids", "TEXT DEFAULT ''"),
    ("task_messages", "engine_uid", "VARCHAR(36) DEFAULT NULL"),
)

_ISSUE_646_UID_UNIQUE_INDEXES = (
    "CREATE UNIQUE INDEX idx_agent_runtimes_engine_uid ON agent_runtimes(engine_uid)",
    "CREATE UNIQUE INDEX idx_runtime_credentials_credential_uid ON runtime_credentials(credential_uid)",
)

_ISSUE_646_UID_PLAIN_INDEXES = (
    "CREATE INDEX idx_agent_tasks_engine_uid ON agent_tasks(engine_uid)",
    "CREATE INDEX idx_agent_type_runtime_pool_engine_uid ON agent_type_runtime_pool(engine_uid)",
    "CREATE INDEX idx_engine_capabilities_engine_uid ON engine_capabilities(engine_uid)",
    "CREATE INDEX idx_task_messages_engine_uid ON task_messages(engine_uid)",
)

_ISSUE_646_BACKFILL_BATCH = 1000

_ISSUE_646_UID_MIGRATION_REPORT: dict = {}


def get_issue_646_uid_migration_report() -> dict:
    return dict(_ISSUE_646_UID_MIGRATION_REPORT)


def _issue_646_create_index(c, ddl: str) -> None:
    if _mysql_backend():
        try:
            c.execute(ddl)
        except Exception as e:
            if "1061" not in str(e) and "already exists" not in str(e).lower():
                raise
    else:
        import re as _re
        sqlite_ddl = _re.sub(r"^CREATE(\s+UNIQUE)?\s+INDEX\s+",
                             lambda m: f"{m.group(0)}IF NOT EXISTS ", ddl, count=1)
        c.execute(sqlite_ddl)


def _issue_646_column_ddl(ddl: str) -> str:
    head = ddl.strip().split()[0].upper() if ddl.strip() else ""
    if _mysql_backend() and head in ("TEXT", "MEDIUMTEXT", "LONGTEXT"):
        return f"{head} NULL"
    return ddl


def _foreign_owner_will_run(table: str) -> bool:
    try:
        from src.kernel import table_ownership as _own
        owner = _own.foreign_owner(table)
        if not owner:
            return False
        dom = current_migration_domain()
        if not dom:
            log.warning(f"[PRECHECK] `{table}` 归 {owner} 域，但本进程未注入迁移域"
                        f"（单库/角色回落）：归属不能替代实测，按未建成处理")
            return False
        log.warning(f"[PRECHECK_SKIP] `{table}` 归 {owner} 域，由该域进程执行并核验；"
                    f"本进程（{dom}）不核验")
        return True
    except Exception as exc:
        log.warning(f"[PRECHECK] ownership probe failed on `{table}`: {exc}")
        return False


def _issue_646_columns_missing(c) -> list:
    missing = []
    for tbl, col, _ddl in _ISSUE_646_UID_COLUMNS:
        if _foreign_owner_will_run(tbl):
            continue
        cols = [r[1] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()]
        if col not in cols:
            missing.append(f"{tbl}.{col}")
    return missing


def _migration_646_add_uid_columns(conn=None) -> None:
    conn = conn if conn is not None else db
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        for tbl, col, ddl in _ISSUE_646_UID_COLUMNS:
            _ensure_column(c, tbl, col, _issue_646_column_ddl(ddl))
        for ddl in _ISSUE_646_UID_UNIQUE_INDEXES + _ISSUE_646_UID_PLAIN_INDEXES:
            try:
                _issue_646_create_index(c, ddl)
            except Exception as e:
                log.warning(f"Issue #646 索引创建失败（幂等重试）: {ddl} -> {e}")
        missing = _issue_646_columns_missing(c)
        if missing:
            log.error(f"Issue #646 加列未完成（不盖章，下次启动重试）: {', '.join(missing)}")
            raise RuntimeError(
                f"issue-646-add-uid-columns 未完成（列未建成不盖章，下次启动重试）: "
                f"{', '.join(missing)}")
        conn.commit()


def _migration_646_backfill_uids(conn=None) -> dict:
    from src.kernel.engine_uid import derive_engine_uid, new_credential_uid
    from src.domains.runtime.engine.instances import engine_uid_seed_name
    conn = conn if conn is not None else db
    if _owned_skip("runtime_credentials", "backfill"):
        return {}
    report = {"duplicated_engine_rows": [], "orphan_pool_rows": [], "orphan_capability_rows": [],
              "orphan_task_runtime": [], "orphan_task_pool_ids": [], "orphan_task_messages": 0,
              "credentials_backfilled": 0, "engines_backfilled": 0, "tasks_backfilled": 0,
              "task_messages_backfilled": 0}

    def _warn(msg):
        log.warning(f"[Issue #646 迁移报告] {msg}")

    c = conn.cursor()
    rows = c.execute("SELECT id FROM runtime_credentials WHERE credential_uid IS NULL OR credential_uid=''").fetchall()
    for (cid,) in rows:
        c.execute("UPDATE runtime_credentials SET credential_uid=? WHERE id=?", (new_credential_uid(), cid))
        report["credentials_backfilled"] += 1
    cred_uid_by_id = {r[0]: (r[1] or "") for r in
                      c.execute("SELECT id, credential_uid FROM runtime_credentials").fetchall()}

    engine_rows = c.execute(
        "SELECT id, credential_id, name, scope, owner_id, host_name, engine_uid FROM agent_runtimes "
        "ORDER BY id").fetchall()
    uid_by_id: dict = {}
    natural_key_seen: dict = {}
    uid_owner: dict = {}

    for rid, cred_id, name, scope, owner_id, host_name, existing_uid in engine_rows:
        key = (cred_uid_by_id.get(cred_id, "") if cred_id else "",
               engine_uid_seed_name(name or ""), (scope or "").strip().lower(),
               (owner_id or "").strip().lower(), (host_name or "").strip().lower())
        if existing_uid:
            uid_by_id[rid] = existing_uid
            uid_owner.setdefault(existing_uid, rid)
            natural_key_seen.setdefault(key, rid)
            continue
        cred_uid = cred_uid_by_id.get(cred_id, "") if cred_id else ""
        uid = derive_engine_uid(cred_uid, engine_uid_seed_name(name or ""),
                                scope or "", owner_id or "", host_name or "")
        if key in natural_key_seen or uid in uid_owner:
            kept_id = natural_key_seen.get(key) or uid_owner.get(uid)
            c.execute("UPDATE agent_runtimes SET engine_uid=NULL WHERE id=?", (rid,))
            report["duplicated_engine_rows"].append(
                {"id": rid, "kept_id": kept_id, "name": name})
            _warn(f"agent_runtimes 自然键重复行 id={rid}（保留 id={kept_id}）: {name}")
            continue
        c.execute("UPDATE agent_runtimes SET engine_uid=? WHERE id=?", (uid, rid))
        natural_key_seen[key] = rid
        uid_owner[uid] = rid
        uid_by_id[rid] = uid
        report["engines_backfilled"] += 1

    name_by_id = {r[0]: (r[1] or r[2] or "") for r in
                  c.execute("SELECT id, COALESCE(display_name, name), name FROM agent_runtimes").fetchall()}

    for tbl, orphan_key in (("agent_type_runtime_pool", "orphan_pool_rows"),
                            ("engine_capabilities", "orphan_capability_rows")):
        prow = c.execute(f"SELECT id, runtime_id FROM {tbl} WHERE engine_uid IS NULL OR engine_uid=''").fetchall()
        for pid, rid in prow:
            uid = uid_by_id.get(rid)
            if uid:
                c.execute(f"UPDATE {tbl} SET engine_uid=? WHERE id=?", (uid, pid))
            else:
                c.execute(f"UPDATE {tbl} SET engine_uid=NULL WHERE id=?", (pid,))
                report[orphan_key].append({"id": pid, "runtime_id": rid})
                _warn(f"{tbl} 孤儿引用 id={pid} runtime_id={rid}（置 NULL，请改绑/清理）")

    import json as _json
    _cursor = ""
    while True:
        batch = c.execute(
            "SELECT id, runtime_id, pool_engine_ids FROM agent_tasks "
            "WHERE (engine_uid IS NULL OR engine_uid='') AND id > ? "
            "ORDER BY id LIMIT ?",
            (_cursor, _ISSUE_646_BACKFILL_BATCH)).fetchall()
        if not batch:
            break
        for tid, rid, pool_json in batch:
            uid = uid_by_id.get(rid)
            snapshot = name_by_id.get(rid, "")
            if not uid:
                report["orphan_task_runtime"].append({"task_id": tid, "runtime_id": rid})
                _warn(f"agent_tasks 孤儿 runtime 引用 task={tid} runtime_id={rid}")
            pool_uid_json = ""
            if pool_json:
                try:
                    ids = _json.loads(pool_json)
                    int_ids = [i for i in ids if isinstance(i, int)]
                    uid_list = [uid_by_id.get(i) for i in int_ids]
                    orphan_ids = [i for i, u in zip(int_ids, uid_list) if u is None]
                    if orphan_ids:
                        report["orphan_task_pool_ids"].append(
                            {"task_id": tid, "orphan_engine_ids": orphan_ids})
                        _warn(f"agent_tasks.pool_engine_ids 含孤儿 id: task={tid} "
                              f"orphan_ids={orphan_ids}（镜像置 null，不静默丢弃）")
                    pool_uid_json = _json.dumps([u for u in uid_list if u])
                except Exception:
                    pool_uid_json = ""
            c.execute(
                "UPDATE agent_tasks SET engine_uid=?, engine_name_snapshot=?, pool_engine_uids=? WHERE id=?",
                (uid, snapshot, pool_uid_json, tid))
            report["tasks_backfilled"] += 1
        _cursor = batch[-1][0]
        if len(batch) < _ISSUE_646_BACKFILL_BATCH:
            break

    _cursor = 0
    while True:
        batch = c.execute(
            "SELECT tm.id, tm.task_id, at.engine_uid FROM task_messages tm "
            "LEFT JOIN agent_tasks at ON tm.task_id = at.id "
            "WHERE (tm.engine_uid IS NULL OR tm.engine_uid='') AND tm.id > ? "
            "ORDER BY tm.id LIMIT ?",
            (_cursor, _ISSUE_646_BACKFILL_BATCH)).fetchall()
        if not batch:
            break
        for mid, tid, uid in batch:
            if uid:
                c.execute("UPDATE task_messages SET engine_uid=? WHERE id=?", (uid, mid))
                report["task_messages_backfilled"] += 1
            else:
                report["orphan_task_messages"] += 1
        _cursor = batch[-1][0]
        if len(batch) < _ISSUE_646_BACKFILL_BATCH:
            break

    conn.commit()
    report["report_file"] = _write_uid_migration_report_file(conn, "646", report)
    _ISSUE_646_UID_MIGRATION_REPORT.clear()
    _ISSUE_646_UID_MIGRATION_REPORT.update(report)
    orphans = (len(report["duplicated_engine_rows"]) + len(report["orphan_pool_rows"])
               + len(report["orphan_capability_rows"]) + len(report["orphan_task_runtime"])
               + len(report["orphan_task_pool_ids"]) + report["orphan_task_messages"])
    log.info(f"Issue #646 uid 回填完成：credential={report['credentials_backfilled']} "
             f"engine={report['engines_backfilled']} task={report['tasks_backfilled']} "
             f"message={report['task_messages_backfilled']} 孤儿引用={orphans}（标准环境为 0）")
    return report


_ISSUE_646_FK_DROPS = (
    "ALTER TABLE agent_type_runtime_pool DROP FOREIGN KEY fk_pool_engine_uid",
    "ALTER TABLE engine_capabilities DROP FOREIGN KEY fk_cap_engine_uid",
    "ALTER TABLE agent_runtimes DROP FOREIGN KEY fk_runtime_credential_uid",
)
_ISSUE_646_FK_DDLS = (
    "ALTER TABLE agent_type_runtime_pool ADD CONSTRAINT fk_pool_engine_uid "
    "FOREIGN KEY (engine_uid) REFERENCES agent_runtimes(engine_uid) ON DELETE RESTRICT",
    "ALTER TABLE engine_capabilities ADD CONSTRAINT fk_cap_engine_uid "
    "FOREIGN KEY (engine_uid) REFERENCES agent_runtimes(engine_uid) ON DELETE RESTRICT",
    "ALTER TABLE agent_runtimes ADD CONSTRAINT fk_runtime_credential_uid "
    "FOREIGN KEY (credential_uid) REFERENCES runtime_credentials(credential_uid) ON DELETE RESTRICT",
)


def _migration_646_mysql_fks(conn=None) -> None:
    if _owned_skip("agent_runtimes", "fk"):
        return

    if not _mysql_backend():
        log.info("Issue #646: SQLite 后端跳过 MySQL FK（回填+显式清理链已保证无悬挂）")
        return
    conn = conn if conn is not None else db
    c = conn.cursor()
    for drop in _ISSUE_646_FK_DROPS:
        try:
            c.execute(drop)
        except Exception:
            pass
    for ddl in _ISSUE_646_FK_DDLS:
        try:
            c.execute(ddl)
        except Exception as e:
            s = str(e).lower()
            if "1826" in s or "121" in s or "already exists" in s or "duplicate" in s:
                continue
            log.warning(f"Issue #646 FK 建立失败（幂等重试）: {ddl} -> {e}")
    conn.commit()


register_migration(
    "202611080011", "issue-646-add-uid-columns", "safe",
    lambda: _migration_646_add_uid_columns(),
    domains=("runtime",))
register_migration(
    "202611080012", "issue-646-backfill-uids", "backfill",
    lambda: _migration_646_backfill_uids(),
    domains=("runtime",))
from src.domains.runtime.migrations.sandbox_origin import (
    add_sandbox_origin as _fn_sandbox_origin,
    verify_sandbox_origin as _post_sandbox_origin,
)
register_migration(
    version="202612180017",
    name="sandbox-origin-ownership",
    kind="safe",
    domains=("mgmt", "runtime"),
    fn=_fn_sandbox_origin,
    post_check=_post_sandbox_origin,
)
from src.domains.runtime.migrations.sandbox_origin_backfill_batched import (
    backfill_sandbox_origin_batched as _fn_sandbox_origin_backfill,
    verify_sandbox_origin_backfill as _post_sandbox_origin_backfill,
)
register_migration(
    version="202612230003",
    name="sandbox-origin-backfill-batched",
    kind="safe",
    domains=("mgmt", "runtime"),
    fn=_fn_sandbox_origin_backfill,
    post_check=_post_sandbox_origin_backfill,
)
from src.domains.runtime.migrations.sandbox_tombstone_at import (
    run_sandbox_tombstone_at as _fn_sandbox_tombstone_at,
    verify_sandbox_tombstone_at as _post_sandbox_tombstone_at,
)
register_migration(
    version="202612180015",
    name="sandbox-tombstone-at",
    kind="safe",
    domains=("mgmt", "runtime"),
    fn=_fn_sandbox_tombstone_at,
    post_check=_post_sandbox_tombstone_at,
)
from src.domains.runtime.migrations.sandbox_observed_view import (
    add_sandbox_observed_view as _fn_sandbox_observed_view,
    verify_sandbox_observed_view as _post_sandbox_observed_view,
)
register_migration(
    version="202612180014",
    name="sandbox-observed-view",
    kind="safe",
    domains=("mgmt", "runtime"),
    fn=_fn_sandbox_observed_view,
    post_check=_post_sandbox_observed_view,
)
from src.domains.runtime.migrations.ensure_cloud_sandboxes_table import MIGRATION as _M_CLOUD_SB
register_migration(**_M_CLOUD_SB)
from src.domains.runtime.migrations.sandbox_lifecycle_events_table import (
    MIGRATION as _M_SB_LIFECYCLE,
)
register_migration(**_M_SB_LIFECYCLE)
from src.domains.runtime.migrations.event_agent_logs import MIGRATION as _M_EVENT_AGENT_LOGS
register_migration(**_M_EVENT_AGENT_LOGS)
from src.domains.runtime.migrations.ensure_runtime_type_info_columns import MIGRATION as _M_RT_COLS
register_migration(**_M_RT_COLS)
from src.domains.runtime.migrations.agent_run_columns import MIGRATION as _M_AGENT_RUN_COLS
register_migration(**_M_AGENT_RUN_COLS)
from src.domains.runtime.migrations.ensure_pr_review_dedupe_guard_table import (
    MIGRATION as _M_PR_REVIEW_DEDUPE_GUARD,
)
register_migration(**_M_PR_REVIEW_DEDUPE_GUARD)
from src.domains.runtime.migrations.ensure_pr_review_dedupe_keys_table import (
    MIGRATION as _M_PR_REVIEW_DEDUPE_KEYS,
)
register_migration(**_M_PR_REVIEW_DEDUPE_KEYS)
from src.domains.runtime.migrations.ensure_distributed_locks_table import (
    MIGRATION as _M_DISTRIBUTED_LOCKS,
)
register_migration(**_M_DISTRIBUTED_LOCKS)
from src.domains.runtime.migrations.plugin_desired_plugins_and_install_queue import (
    _ensure_desired_plugins_and_queue as _fn_issue5490_plugin_queue,
    _verify_desired_plugins_and_queue as _postcheck_issue5490_plugin_queue,
)
register_migration(
    version="202612040007",
    name="issue5490-desired-plugins-and-install-queue",
    kind="safe",
    domains=("runtime",),
    fn=_fn_issue5490_plugin_queue,
    post_check=_postcheck_issue5490_plugin_queue,
)
from src.domains.runtime.migrations.a2a_dispatch_fingerprint import (
    ensure_a2a_dispatch_fingerprint_table as _ensure_a2a_fp_table,
    verify_a2a_dispatch_fingerprint_table as _verify_a2a_fp_table,
)
register_migration(
    version="202611280003",
    name="ensure-a2a-dispatch-fingerprint-table",
    kind="safe",
    fn=_ensure_a2a_fp_table,
    domains=("runtime",),
    post_check=_verify_a2a_fp_table,
)
from src.domains.runtime.migrations.run_id_registry_table import (
    _ensure_run_id_registry_table as _fn_run_id_registry,
    _verify_run_id_registry_table as _postcheck_run_id_registry,
)
register_migration(
    version="202611280004",
    name="issue4913-run-id-registry-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_run_id_registry,
    post_check=_postcheck_run_id_registry,
)
from src.domains.runtime.migrations.worker_instances_table import (
    MIGRATION as _M_WORKER_INSTANCES,
)
register_migration(**_M_WORKER_INSTANCES)
from src.domains.runtime.migrations.cloud_sandboxes_state_refresh_index import (
    MIGRATION as _M_CLOUD_SB_STATE_REFRESH_IDX,
)
register_migration(**_M_CLOUD_SB_STATE_REFRESH_IDX)
def _fn_platform_webhook_declaration_columns() -> None:
    from src.kernel.session_manager import db as _db

    cols = ("webhook_action_map", "webhook_body_paths",
            "webhook_content_key_paths", "webhook_redact_keys",
            "webhook_object_family_paths")
    conn = _migration_conn("mgmt", default=_db)
    c = conn.cursor()
    for col in cols:
        _ensure_column(c, "grape_t_repo_platforms", col,
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True,
                       strict=True, force=True)
    conn.commit()
    present = {r[1] for r in c.execute("PRAGMA table_info(grape_t_repo_platforms)").fetchall()}
    missing = sorted(set(cols) - present)
    if missing:
        raise RuntimeError(f"grape_t_repo_platforms 缺列 {missing}（迁移未完成，不盖章）")


register_migration(
    version="202612020001",
    name="platform-webhook-declaration-columns",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_platform_webhook_declaration_columns,
)


def _fn_seed_platform_bot_from_meta() -> None:
    import json as _json

    from src.domains.mgmt.auth.credential_crypto import encrypt
    from src.kernel.session_manager import db as _db

    mgmt_conn = _migration_conn("mgmt", default=_db)
    meta_conn = _migration_conn("runtime", default=_db)
    c = mgmt_conn.cursor()
    mc = meta_conn.cursor()

    def _meta(key: str) -> str:
        row = mc.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return (row[0] or "") if row else ""

    rows = c.execute("SELECT provider, bot_username, bot_token_enc "
                     "FROM grape_t_repo_platforms").fetchall()
    snapshot: dict = {}
    changed: list = []
    for provider, cur_user, cur_token in rows:
        token = (_meta(f"global_bot_{provider}_token") or "").strip()
        username = (_meta(f"global_bot_{provider}_username") or "").strip()
        if not token and not username:
            continue
        snapshot[str(provider)] = {
            "bot_username": cur_user or "",
            "bot_token_enc": cur_token or "",
            "meta_keys": [f"global_bot_{provider}_token",
                          f"global_bot_{provider}_username"],
        }
        new_token = (cur_token or "") or (encrypt(token) if token else "")
        new_user = (cur_user or "") or username
        if (new_token, new_user) != ((cur_token or ""), (cur_user or "")):
            c.execute(
                "UPDATE grape_t_repo_platforms SET bot_token_enc=?, bot_username=?, "
                "updated_at=datetime('now') WHERE provider=?",
                (new_token, new_user, provider))
            changed.append(provider)
    mgmt_conn.commit()
    if snapshot and not _meta("platform_bot_seed_rollback_v1"):
        mc.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                   ("platform_bot_seed_rollback_v1",
                    _json.dumps(snapshot, ensure_ascii=False, sort_keys=True)))
        meta_conn.commit()
    log.info(f"202612020002 平台 bot 单一真源回填完成（写入 {changed or '无'}；"
             "meta 快照 platform_bot_seed_rollback_v1）")


def _postcheck_seed_platform_bot_from_meta() -> None:
    import json as _json

    from src.kernel.session_manager import db as _db

    mgmt_conn = _migration_conn("mgmt", default=_db)
    meta_conn = _migration_conn("runtime", default=_db)
    c = mgmt_conn.cursor()
    mc = meta_conn.cursor()

    def _meta(key: str) -> str:
        row = mc.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return (row[0] or "") if row else ""

    rows = c.execute("SELECT provider, bot_username, bot_token_enc "
                     "FROM grape_t_repo_platforms").fetchall()
    row_by_provider = {str(p): (u or "", t or "") for p, u, t in rows}
    missing: list = []
    plaintexts: list = []
    for provider, cur_user, cur_token in rows:
        token = (_meta(f"global_bot_{provider}_token") or "").strip()
        username = (_meta(f"global_bot_{provider}_username") or "").strip()
        if token and not (cur_token or ""):
            missing.append(f"{provider}.bot_token_enc")
        if username and not (cur_user or ""):
            missing.append(f"{provider}.bot_username")
        if token:
            plaintexts.append(token)
    if missing:
        raise RuntimeError(
            "202612020002 post_check 未收敛：平台行未按 meta 播种 "
            f"{sorted(missing)}（不盖章，下次启动重试）")

    snapshot_raw = _meta("platform_bot_seed_rollback_v1")
    if plaintexts and not snapshot_raw:
        raise RuntimeError(
            "202612020002 post_check 未收敛：存在待播种 meta 值但缺少回滚快照 "
            "platform_bot_seed_rollback_v1（不盖章，下次启动重试）")
    if snapshot_raw:
        try:
            snapshot = _json.loads(snapshot_raw)
        except Exception as e:
            raise RuntimeError(
                f"202612020002 post_check 未收敛：回滚快照不是合法 JSON: {e}") from e
        if not isinstance(snapshot, dict):
            raise RuntimeError(
                "202612020002 post_check 未收敛：回滚快照结构应为 provider -> 迁移前状态")
        for provider, entry in snapshot.items():
            if not isinstance(entry, dict) or not (
                    {"bot_username", "bot_token_enc", "meta_keys"} <= set(entry)):
                raise RuntimeError(
                    "202612020002 post_check 未收敛：回滚快照缺少 "
                    f"provider={provider} 的 bot_username/bot_token_enc/meta_keys")
            cur_user, cur_token = row_by_provider.get(str(provider), ("", ""))
            pre_user = entry.get("bot_username") or ""
            pre_token = entry.get("bot_token_enc") or ""
            if pre_token and cur_token != pre_token:
                raise RuntimeError(
                    "202612020002 post_check 未收敛：平台行已有 bot_token_enc 被改写 "
                    f"(provider={provider}，破坏幂等不覆盖语义)")
            if pre_user and cur_user != pre_user:
                raise RuntimeError(
                    "202612020002 post_check 未收敛：平台行已有 bot_username 被改写 "
                    f"(provider={provider}，破坏幂等不覆盖语义)")
        if any(p and p in snapshot_raw for p in plaintexts):
            raise RuntimeError(
                "202612020002 post_check 未收敛：回滚快照复制了 meta 明文令牌"
                "（快照只应记录迁移前平台行密文/空与 meta 键名）")
    log.info("202612020002 post_check 通过：平台行已播种、回滚快照在位且不含明文")


register_migration(
    version="202612020002",
    name="platform-bot-single-source-backfill",
    kind="backfill",
    domains=("mgmt",),
    fn=_fn_seed_platform_bot_from_meta,
    post_check=_postcheck_seed_platform_bot_from_meta,
)

register_migration(
    "202611080013", "issue-646-mysql-fks", "safe",
    lambda: _migration_646_mysql_fks(),
    domains=("runtime",))



_ISSUE_868_SESSION_UID_COLUMNS = (
    ("devops_agent_session", "engine_uid", "VARCHAR(36) DEFAULT NULL"),
    ("chat_agent_session", "engine_uid", "VARCHAR(36) DEFAULT NULL"),
)

_ISSUE_868_SESSION_UID_INDEXES = (
    "CREATE INDEX idx_devops_agent_session_engine_uid ON devops_agent_session(engine_uid)",
    "CREATE INDEX idx_chat_agent_session_engine_uid ON chat_agent_session(engine_uid)",
)

_ISSUE_868_SESSION_UID_MIGRATION_REPORT: dict = {}


def _uid_migration_report_path(conn, issue_tag: str) -> str:
    db_file = ""
    try:
        main = [r for r in conn.execute("PRAGMA database_list").fetchall() if r[1] == "main"]
        db_file = (main[0][2] or "") if main else ""
    except Exception:
        db_file = ""
    if db_file and ":memory:" not in db_file:
        return f"{db_file}.issue-{issue_tag}-migration-report.json"
    if conn is db:
        try:
            from src.kernel.session_manager import _db_path
            return os.path.join(os.path.dirname(os.path.abspath(_db_path)),
                                f"issue-{issue_tag}-migration-report.json")
        except Exception:
            return ""
    return ""


def _write_uid_migration_report_file(conn, issue_tag: str, report: dict) -> str:
    path = _uid_migration_report_path(conn, issue_tag)
    if not path:
        return ""
    try:
        payload = {"generated_at": _now_iso(), "issue": issue_tag, "report": report}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        log.info(f"[Issue #{issue_tag}] 迁移报告已落盘: {path}")
        return path
    except Exception as e:
        log.warning(f"[Issue #{issue_tag}] 迁移报告落盘失败（不阻断迁移）: {e}")
        return ""


def get_issue_868_session_uid_migration_report() -> dict:
    return dict(_ISSUE_868_SESSION_UID_MIGRATION_REPORT)


def _issue_868_session_columns_missing(c) -> list:
    missing = []
    for tbl, col, _ddl in _ISSUE_868_SESSION_UID_COLUMNS:
        if _foreign_owner_will_run(tbl):
            continue
        try:
            cols = [r[1] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()]
        except Exception:
            cols = []
        if col not in cols:
            missing.append(f"{tbl}.{col}")
    return missing


def _migration_868_add_session_uid_columns(conn=None) -> None:
    conn = conn if conn is not None else db
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        for tbl, col, ddl in _ISSUE_868_SESSION_UID_COLUMNS:
            _ensure_column(c, tbl, col, _issue_646_column_ddl(ddl))
        for ddl in _ISSUE_868_SESSION_UID_INDEXES:
            try:
                _issue_646_create_index(c, ddl)
            except Exception as e:
                log.warning(f"Issue #868 索引创建失败（幂等重试）: {ddl} -> {e}")
        missing = _issue_868_session_columns_missing(c)
        if missing:
            log.error(f"Issue #868 加列未完成（不盖章，下次启动重试）: {', '.join(missing)}")
            raise RuntimeError(
                f"issue-868-session-uid-columns 未完成（列未建成不盖章，下次启动重试）: "
                f"{', '.join(missing)}")
        conn.commit()


def _migration_868_backfill_session_uids(conn=None) -> dict:
    conn = conn if conn is not None else db
    if _owned_skip("devops_agent_session", "backfill"):
        return {}
    report = {"devops_sessions_backfilled": 0, "chat_sessions_backfilled": 0,
              "orphan_devops_sessions": [], "orphan_chat_sessions": [],
              "update_unmatched_sessions": []}

    def _warn(msg):
        log.warning(f"[Issue #868 迁移报告] {msg}")

    c = conn.cursor()
    missing = _issue_868_session_columns_missing(c)
    if missing:
        log.error(f"Issue #868 回填预检失败（会话表缺列，不盖章，下次启动重试）: {', '.join(missing)}")
        raise RuntimeError(
            f"issue-868-backfill-session-uids 预检未通过（列未建成不盖章，下次启动重试）: "
            f"{', '.join(missing)}")
    try:
        uid_by_id = {r[0]: (r[1] or "") for r in
                     c.execute("SELECT id, engine_uid FROM agent_runtimes").fetchall()}
    except Exception as e:
        log.error(f"Issue #868 回填预检失败（agent_runtimes 不可读，不盖章，下次启动重试）: {e}")
        raise RuntimeError(f"issue-868-backfill-session-uids 预检未通过（agent_runtimes 不可读）: {e}") from e
    for tbl, ok_key, orphan_key in (
            ("devops_agent_session", "devops_sessions_backfilled", "orphan_devops_sessions"),
            ("chat_agent_session", "chat_sessions_backfilled", "orphan_chat_sessions")):
        try:
            rows = c.execute(
                f"SELECT id, runtime_id FROM {tbl} WHERE (engine_uid IS NULL OR engine_uid='')").fetchall()
        except Exception as e:
            log.warning(f"Issue #868 回填跳过 {tbl}: {e}")
            continue
        for sid, rid in rows:
            uid = uid_by_id.get(rid) if rid else None
            if uid:
                cur = c.execute(f"UPDATE {tbl} SET engine_uid=? WHERE id=?", (uid, sid))
                if getattr(cur, "rowcount", 0) == 1:
                    report[ok_key] += 1
                else:
                    report["update_unmatched_sessions"].append(
                        {"table": tbl, "session_id": sid, "runtime_id": rid, "uid": uid})
                    _warn(f"{tbl} 回填 UPDATE 未命中（rowcount!=1）session={sid} "
                          f"runtime_id={rid}（不计数 backfilled，入异常报告）")
            else:
                cur = c.execute(f"UPDATE {tbl} SET engine_uid=NULL WHERE id=?", (sid,))
                if getattr(cur, "rowcount", 0) != 1:
                    report["update_unmatched_sessions"].append(
                        {"table": tbl, "session_id": sid, "runtime_id": rid, "uid": None})
                    _warn(f"{tbl} 孤儿置 NULL UPDATE 未命中（rowcount!=1）session={sid} "
                          f"runtime_id={rid}（入异常报告）")
                    continue
                report[orphan_key].append({"session_id": sid, "runtime_id": rid})
                _warn(f"{tbl} 孤儿/未绑定 runtime 引用 session={sid} runtime_id={rid}（uid 置 NULL，请改绑/清理）")
    conn.commit()
    report["report_file"] = _write_uid_migration_report_file(conn, "868", report)
    _ISSUE_868_SESSION_UID_MIGRATION_REPORT.clear()
    _ISSUE_868_SESSION_UID_MIGRATION_REPORT.update(report)
    orphans = len(report["orphan_devops_sessions"]) + len(report["orphan_chat_sessions"])
    log.info(f"Issue #868 会话 uid 回填完成：devops={report['devops_sessions_backfilled']} "
             f"chat={report['chat_sessions_backfilled']} 孤儿引用={orphans} "
             f"未命中UPDATE={len(report['update_unmatched_sessions'])}（标准环境为 0）")
    return report


register_migration(
    "202611030005", "issue-868-session-uid-columns", "safe",
    lambda: _migration_868_add_session_uid_columns(),
    domains=("runtime",))
register_migration(
    "202611030006", "issue-868-backfill-session-uids", "backfill",
    lambda: _migration_868_backfill_session_uids(),
    domains=("runtime",))




_ISSUE_1011_ANCHOR_COLUMNS = (
    ("agent_runtimes", "engine_type", "TEXT DEFAULT ''"),
    ("agent_runtimes", "provider_id", "TEXT DEFAULT ''"),
    ("agent_runtimes", "template_id", "TEXT DEFAULT ''"),
    ("agent_runtimes", "provider_uid", "VARCHAR(36) DEFAULT ''"),
    ("agent_runtimes", "template_uid", "VARCHAR(36) DEFAULT ''"),
)


def _migration_1011_add_engine_anchor_columns(conn=None) -> None:
    conn = conn if conn is not None else db
    c = conn.cursor()
    for tbl, col, ddl in _ISSUE_1011_ANCHOR_COLUMNS:
        _ensure_column(c, tbl, col, ddl)
    conn.commit()


def _migration_1011_backfill_rederive_engine_uids(conn=None) -> dict:
    from src.kernel.engine_uid import derive_engine_uid
    from src.domains.runtime.engine.instances import engine_uid_seed_name
    from src.domains.mgmt.user.db import rebase_engine_uid_references
    conn = conn if conn is not None else _migration_conn("runtime")
    report = {"engines_total": 0, "engines_rederived": 0, "engines_unchanged": 0,
              "rebased": [], "rebase_reports": [], "duplicated_engine_rows": []}

    c = conn.cursor()
    if _foreign_owner_will_run("agent_runtimes"):
        return report
    cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
    missing = [col for (_t, col, _d) in _ISSUE_1011_ANCHOR_COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"issue-1011-backfill-rederive-engine-uids 预检未通过（锚快照列未建成"
            f"不盖章，下次启动重试）: {', '.join(missing)}")
    rows = c.execute(
        "SELECT id, name, scope, owner_id, host_name, engine_type, provider_id, "
        "template_id, provider_uid, template_uid, engine_uid, credential_uid, credential_id "
        "FROM agent_runtimes ORDER BY id").fetchall()
    cred_uid_by_id = {}
    try:
        cred_uid_by_id = {r[0]: (r[1] or "") for r in
                          c.execute("SELECT id, credential_uid FROM runtime_credentials").fetchall()}
    except Exception as _e:
        log.warning(f"Issue #1011 重派生：runtime_credentials.credential_uid 读取失败"
                    f"（credential_id>0 行将按空 cred_uid 派生）: {_e}")
    uid_owner: dict = {r[10]: r[0] for r in rows if r[10]}
    for (rid, name, scope, owner_id, host_name, engine_type, provider_id,
         template_id, provider_uid, template_uid, old_uid, cred_uid, cred_id) in rows:
        report["engines_total"] += 1
        _cred_uid = (cred_uid or "") or cred_uid_by_id.get(cred_id or 0, "")
        new_uid = derive_engine_uid(
            _cred_uid, engine_uid_seed_name(name or ""), scope or "", owner_id or "", host_name or "",
            engine_type=engine_type or "", provider_id=provider_id or "",
            template_id=template_id or "", provider_uid=provider_uid or "",
            template_uid=template_uid or "")
        if old_uid and new_uid == old_uid:
            report["engines_unchanged"] += 1
            continue
        holder = uid_owner.get(new_uid)
        if holder and holder != rid:
            report["duplicated_engine_rows"].append(
                {"runtime_id": rid, "kept_id": holder, "name": name,
                 "old_engine_uid": old_uid or "", "new_engine_uid": new_uid})
            c.execute("UPDATE agent_runtimes SET engine_uid=NULL WHERE id=?", (rid,))
            if old_uid and uid_owner.get(old_uid) == rid:
                uid_owner.pop(old_uid, None)
            if old_uid and old_uid != new_uid:
                _rb = rebase_engine_uid_references(c, old_uid, new_uid)
                report["rebase_reports"].append({"runtime_id": rid, "report": _rb})
            log.warning(f"[Issue #1011 迁移报告] agent_runtimes 重行 id={rid} 归并到 id={holder}"
                        f"（同一 engine_uid）: {name}")
            continue
        report["engines_rederived"] += 1
        report["rebased"].append({"runtime_id": rid, "old_engine_uid": old_uid or "",
                                  "new_engine_uid": new_uid})
        if old_uid:
            _rb = rebase_engine_uid_references(c, old_uid, new_uid)
            report["rebase_reports"].append({"runtime_id": rid, "report": _rb})
            if _rb.get("aborted"):
                report["engines_rederived"] -= 1
                continue
            if uid_owner.get(old_uid) == rid:
                uid_owner.pop(old_uid, None)
        else:
            c.execute("UPDATE agent_runtimes SET engine_uid=? WHERE id=?", (new_uid, rid))
        uid_owner[new_uid] = rid
    conn.commit()
    report["report_file"] = _write_uid_migration_report_file(conn, "1011", report)
    log.info(f"Issue #1011 engine_uid 重派生完成：total={report['engines_total']} "
             f"rederived={report['engines_rederived']} unchanged={report['engines_unchanged']}"
             f"（普通引擎重算=原值零变更；云引擎按身份不变量重派 + 引用改绑）")
    return report


def _backfill_missing_migration_reports(conn=None) -> dict:
    conn = conn if conn is not None else db
    out = {}
    tags = {
        "646": ("202611080011", "202611080012"),
        "868": ("202611030005", "202611030006"),
        "1011": ("202611080007", "202611080008"),
    }
    try:
        c = conn.cursor()
        applied = {r[0] for r in
                   c.execute("SELECT version FROM grape_t_schema_migrations").fetchall()}
    except Exception as e:
        log.warning(f"Issue #1011 报告补写：版本表读取失败，跳过: {e}")
        return out
    for tag, versions in tags.items():
        try:
            if not any(v in applied for v in versions):
                continue
            path = _uid_migration_report_path(conn, tag)
            if not path or os.path.exists(path):
                continue
            payload = {"generated_at": _now_iso(), "issue": tag,
                       "note": "迁移已于先前版本执行（本报告为升级后补写，空统计，"
                               "仅供落盘复核；如需真实对账请人工触发迁移重放）",
                       "report": {"backfilled_on_startup": True}}
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            out[tag] = path
            log.info(f"[Issue #1011] 已盖章库迁移报告补写: {path}")
        except Exception as e:
            log.warning(f"[Issue #1011] 报告补写失败（tag={tag}，不阻断启动）: {e}")
    return out


register_migration(
    "202611080014", "issue-1011-engine-anchor-columns", "safe",
    lambda: _migration_1011_add_engine_anchor_columns(),
    domains=("runtime",))



def _migration_202611170047_agent_tasks_pool_selector() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "agent_tasks", "pool_selector", "TEXT DEFAULT ''")
        db.commit()


def _migration_202611170044_autopilot_task_columns() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "autopilot_tasks", "engine_runtime_ids", "TEXT DEFAULT ''")
        _ensure_column(c, "autopilot_tasks", "custom_fields", "TEXT DEFAULT ''")
        _ensure_column(c, "autopilot_tasks", "work_branch", "TEXT DEFAULT ''")
        db.commit()

register_migration(
    "202611080015", "issue-1011-backfill-rederive-engine-uids", "backfill",
    lambda: _migration_1011_backfill_rederive_engine_uids(),
    domains=("runtime",))

register_migration(
    "202611170047", "agent-tasks-pool-selector-definition", "safe",
    lambda: _migration_202611170047_agent_tasks_pool_selector(), domains=("runtime",))

def _migration_202611170046_autopilot_engine_runtime_uids() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "autopilot_tasks", "engine_runtime_uids", "TEXT NOT NULL DEFAULT ''")
        db.commit()

register_migration(
    "202611170044", "autopilot-task-columns-definition", "safe",
    lambda: _migration_202611170044_autopilot_task_columns(), domains=("mgmt",))

register_migration(
    "202611170046", "autopilot-task-engine-runtime-uids", "safe",
    lambda: _migration_202611170046_autopilot_engine_runtime_uids(), domains=("mgmt",))


def _migration_202611240007_autopilot_dispatch_state() -> None:
    from src.domains.mgmt.migrations.autopilot_dispatch_state import run

    run()


register_migration(
    version="202611240007",
    name="autopilot-task-dispatch-state",
    kind="safe",
    domains=("mgmt",),
    fn=_migration_202611240007_autopilot_dispatch_state,
)


def _migration_202611250007_autopilot_state_column_defaults() -> None:
    from src.domains.mgmt.migrations.autopilot_dispatch_state import ensure_state_column_defaults

    ensure_state_column_defaults()


def _postcheck_202611250007_autopilot_state_column_defaults() -> None:
    from src.domains.mgmt.migrations.autopilot_dispatch_state import (
        state_column_defaults_converged,
    )

    state_column_defaults_converged()


register_migration(
    version="202611250007",
    name="autopilot-state-column-defaults",
    kind="cleanup",
    domains=("mgmt",),
    fn=_migration_202611250007_autopilot_state_column_defaults,
    post_check=_postcheck_202611250007_autopilot_state_column_defaults,
)



from src.domains.mgmt.migrations.repo_vcs_health_columns import (
    add_repo_vcs_health_columns as _fn_repo_vcs_health_columns,
    verify_repo_vcs_health_columns as _post_repo_vcs_health_columns,
)
register_migration(
    version="202611250005",
    name="repo-vcs-health-breaker-columns",
    kind="safe",
    fn=_fn_repo_vcs_health_columns,
    domains=("mgmt",),
    post_check=_post_repo_vcs_health_columns,
)



_SANDBOX_CONTROL_TABLES: list[tuple[str, str]] = [
    ("grape_t_sandbox_templates", """
CREATE TABLE IF NOT EXISTS grape_t_sandbox_templates (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL DEFAULT '',
    name VARCHAR(255) NOT NULL,
    template_id VARCHAR(255) NOT NULL,
    alias VARCHAR(255) DEFAULT '',
    description VARCHAR(512) DEFAULT '',
    engines VARCHAR(1024) DEFAULT '[]',
    preinstalled VARCHAR(2048) DEFAULT '{}',
    disk_size_mb INTEGER DEFAULT 0,
    enabled INTEGER DEFAULT 1,
    last_check_at VARCHAR(64) DEFAULT '',
    last_check_status VARCHAR(32) DEFAULT '',
    template_uid VARCHAR(36) DEFAULT NULL,
    last_check_error VARCHAR(512) DEFAULT '',
    source VARCHAR(16) NOT NULL DEFAULT 'manual',
    review_status VARCHAR(16) NOT NULL DEFAULT 'published',
    visibility VARCHAR(16) NOT NULL DEFAULT 'global',
    probe_status VARCHAR(16) NOT NULL DEFAULT 'pending',
    probe_error VARCHAR(512) DEFAULT '',
    last_probe_at VARCHAR(64) DEFAULT '',
    source_status VARCHAR(16) NOT NULL DEFAULT 'unknown',
    last_seen_at VARCHAR(64) DEFAULT '',
    source_checked_at VARCHAR(64) DEFAULT '',
    missing_since VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    updated_at VARCHAR(64) NOT NULL,
    created_by VARCHAR(64) DEFAULT '',
    updated_by VARCHAR(64) DEFAULT ''
)"""),
    ("grape_t_sandbox_provider_config", """
CREATE TABLE IF NOT EXISTS grape_t_sandbox_provider_config (
    id TEXT PRIMARY KEY,
    name VARCHAR(191) NOT NULL DEFAULT '',
    platform VARCHAR(64) NOT NULL DEFAULT '',
    endpoint VARCHAR(512) NOT NULL DEFAULT '',
    api_key_enc TEXT,
    extra_config TEXT,
    enabled INTEGER DEFAULT 1,
    max_sandboxes INTEGER DEFAULT 10,
    runtime_credential_id INTEGER NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_by VARCHAR(64) DEFAULT '',
    provider_uid VARCHAR(36) DEFAULT NULL,
    template_governance VARCHAR(16) NOT NULL DEFAULT 'legacy',
    validation_status VARCHAR(16) NOT NULL DEFAULT '',
    validation_error VARCHAR(512) NOT NULL DEFAULT '',
    validated_at VARCHAR(64) NOT NULL DEFAULT '',
    UNIQUE(provider_uid)
)"""),
    ("grape_t_sandbox_provider_workers", """CREATE TABLE IF NOT EXISTS grape_t_sandbox_provider_workers (
    provider_id TEXT NOT NULL,
    credential_id INTEGER NOT NULL,
    role VARCHAR(16) NOT NULL DEFAULT 'member',
    worker_version VARCHAR(64) DEFAULT '',
    supported_job_types TEXT DEFAULT '[]',
    capabilities_updated_at VARCHAR(64) DEFAULT '',
    created_by VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    PRIMARY KEY (provider_id, credential_id),
    UNIQUE (credential_id)
)"""),
    ("grape_t_engine_template_binding", """
CREATE TABLE IF NOT EXISTS grape_t_engine_template_binding (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    engine_type VARCHAR(64) NOT NULL,
    template_id TEXT NOT NULL,
    -- [沙箱迁移 i7 _ensure_column 散段] 探测上报用状态/版本列（provider-report 写入）
    status VARCHAR(32) DEFAULT '',
    engine_version VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    updated_at VARCHAR(64) NOT NULL,
    -- [多模板共用引擎 spec B1 / 2026-11-04 裁定] 三元组唯一：同 Provider 下不同模板
    -- 可绑定相同引擎（UNIQUE 于 provider_id+engine_type+template_id 三列）；旧版
    -- 二列窄唯一约束曾把该裁定顶掉（上报 handler 2026-11-04 已改三元组 upsert，
    -- 建表 DDL 漏对齐——E2E 实证多模板同引擎上报 500 Duplicate entry '1-hermes'）。
    -- 存量窄约束库由迁移 202611160001 收敛。
    UNIQUE(provider_id, engine_type, template_id),
    FOREIGN KEY (provider_id) REFERENCES grape_t_sandbox_provider_config(id) ON DELETE CASCADE,
    FOREIGN KEY (template_id) REFERENCES grape_t_sandbox_templates(id) ON DELETE CASCADE
)"""),
    ("grape_t_engine_sandbox_toggle", """
CREATE TABLE IF NOT EXISTS grape_t_engine_sandbox_toggle (
    id TEXT PRIMARY KEY,
    engine_type VARCHAR(64) NOT NULL UNIQUE,
    sandbox_on INTEGER NOT NULL DEFAULT 1,
    created_at TEXT,
    updated_at TEXT
)"""),
    ("grape_t_user_llm_credentials", """
CREATE TABLE IF NOT EXISTS grape_t_user_llm_credentials (
    id TEXT PRIMARY KEY,
    user_id VARCHAR(36) NOT NULL,
    provider VARCHAR(64) NOT NULL,
    api_key_enc TEXT NOT NULL,
    base_url VARCHAR(512) DEFAULT '',
    model VARCHAR(128) DEFAULT '',
    enabled INTEGER DEFAULT 1,
    key_version INTEGER DEFAULT 1,
    engine_type VARCHAR(64) NOT NULL DEFAULT 'common',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, engine_type)
)"""),
    ("grape_t_repo_llm_credentials", """
CREATE TABLE IF NOT EXISTS grape_t_repo_llm_credentials (
    id TEXT PRIMARY KEY,
    repo_key VARCHAR(512) NOT NULL,
    engine_type VARCHAR(64) NOT NULL DEFAULT 'common',
    provider VARCHAR(64) NOT NULL DEFAULT '',
    api_key_enc TEXT,
    base_url VARCHAR(512) DEFAULT '',
    model VARCHAR(128) DEFAULT '',
    enabled INTEGER DEFAULT 1,
    updated_by VARCHAR(64) DEFAULT '',
    updated_at TEXT
)"""),
    ("grape_t_egress_admin_policy", """
CREATE TABLE IF NOT EXISTS grape_t_egress_admin_policy (
    id TEXT PRIMARY KEY,
    skill_name    VARCHAR(191) NOT NULL,
    skill_scope   VARCHAR(64) NOT NULL DEFAULT 'official',
    policy        VARCHAR(32) NOT NULL,
    approved_by   VARCHAR(128),
    approved_at   TEXT,
    reason        TEXT,
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at    TEXT DEFAULT (datetime('now')),
    UNIQUE(skill_name, skill_scope)
)"""),
    ("grape_t_engine_sandbox_config", """
CREATE TABLE IF NOT EXISTS grape_t_engine_sandbox_config (
    id TEXT PRIMARY KEY,
    runtime_id    INTEGER NOT NULL,
    engine_name   TEXT NOT NULL,
    sandbox_mode  TEXT NOT NULL DEFAULT 'required',
    degrade_policy TEXT DEFAULT 'compatible',
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at    TEXT DEFAULT (datetime('now')),
    UNIQUE(runtime_id, engine_name)
)"""),
    ("grape_t_engine_sandbox_paths", """
CREATE TABLE IF NOT EXISTS grape_t_engine_sandbox_paths (
    id TEXT PRIMARY KEY,
    backend_name  TEXT NOT NULL,
    path          TEXT NOT NULL,
    access        TEXT NOT NULL DEFAULT 'ro',
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at    TEXT DEFAULT (datetime('now')),
    UNIQUE(backend_name, path)
)"""),
    ("grape_t_engine_sandbox_whitelist", """
CREATE TABLE IF NOT EXISTS grape_t_engine_sandbox_whitelist (
    id TEXT PRIMARY KEY,
    backend_name  TEXT NOT NULL,
    domain        TEXT NOT NULL,
    method        TEXT NOT NULL CHECK(method IN ('GET','POST','PUT','DELETE','PATCH')),
    path_prefix   TEXT NOT NULL DEFAULT '*',
    scheme        TEXT NOT NULL DEFAULT 'https' CHECK(scheme IN ('http','https')),
    port          INTEGER NOT NULL DEFAULT 443 CHECK(port BETWEEN 1 AND 65535),
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at    TEXT DEFAULT (datetime('now')),
    UNIQUE(backend_name, domain, method, scheme, port)
)"""),
    ("grape_t_task_proxy_tokens", """
CREATE TABLE IF NOT EXISTS grape_t_task_proxy_tokens (
    id TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    token_hash   TEXT NOT NULL,
    backend_name TEXT NOT NULL,
    created_at   TEXT DEFAULT (datetime('now')),
    expires_at   TEXT,
    UNIQUE(task_id, backend_name)
)"""),
    ("grape_t_egress_admin_exception", """
CREATE TABLE IF NOT EXISTS grape_t_egress_admin_exception (
    id TEXT PRIMARY KEY,
    host          VARCHAR(255) NOT NULL,
    host_type     VARCHAR(16) NOT NULL,
    ports         VARCHAR(256) NOT NULL,
    methods       VARCHAR(256) NOT NULL DEFAULT '["GET"]',
    scope         VARCHAR(16) NOT NULL,
    scope_target  VARCHAR(191) NOT NULL DEFAULT '',
    skill_digest  VARCHAR(128) NOT NULL DEFAULT '',
    ttl           INTEGER NOT NULL DEFAULT 0,
    approved_by   VARCHAR(256) NOT NULL,
    reason        TEXT,
    created_at    TEXT DEFAULT (datetime('now')),
    expires_at    TEXT,
    is_active     INTEGER NOT NULL DEFAULT 1,
    UNIQUE(host, host_type, ports, scope, scope_target)
)"""),
    ("grape_t_system_llm_credentials", """CREATE TABLE IF NOT EXISTS grape_t_system_llm_credentials (
    id TEXT PRIMARY KEY,
    engine_type VARCHAR(64) NOT NULL DEFAULT 'common',
    provider VARCHAR(64) NOT NULL,
    api_key_enc TEXT NOT NULL,
    base_url VARCHAR(512) DEFAULT '',
    model VARCHAR(128) DEFAULT '',
    enabled INTEGER DEFAULT 1,
    created_by VARCHAR(64) DEFAULT '',
    updated_by VARCHAR(64) DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE(engine_type))"""),
    ("grape_t_sandbox_template_tombstones", """CREATE TABLE IF NOT EXISTS grape_t_sandbox_template_tombstones (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    template_id VARCHAR(255) NOT NULL,
    created_at VARCHAR(64) NOT NULL,
    created_by VARCHAR(64) DEFAULT '',
    UNIQUE(provider_id, template_id)
)"""),
    ("grape_t_engine_template_binding_suppressions", """CREATE TABLE IF NOT EXISTS grape_t_engine_template_binding_suppressions (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    engine_type VARCHAR(64) NOT NULL,
    template_id TEXT NOT NULL,
    created_at VARCHAR(64) NOT NULL,
    created_by VARCHAR(64) DEFAULT '',
    UNIQUE(provider_id, engine_type, template_id)
)"""),
]


def _migration_sandbox_control_plane_schema() -> None:
    with db_lock:
        c = db.cursor()
        for _name, ddl in _SANDBOX_CONTROL_TABLES:
            if _owned_skip(_name, "create sandbox control table"):
                continue
            c.execute(ddl)
        _ensure_column(c, "runtime_credentials", "cred_type", "TEXT DEFAULT 'worker'")
        _ensure_column(c, "runtime_credentials", "platform", "TEXT DEFAULT ''")
        _ensure_column(c, "agent_runtimes", "runtime_type", "VARCHAR(32) NOT NULL DEFAULT 'local'")
        _ensure_column(c, "agent_runtimes", "runtime_info", "TEXT", allow_copy=True)
        _OFFICIAL_DOMAINS = [
            ("opengw.clouddeveloper.club", "POST", "*", "https", 443),
            ("api.deepseek.com", "POST", "*", "https", 443),
            ("api.openai.com", "POST", "*", "https", 443),
            ("api.anthropic.com", "POST", "*", "https", 443),
            ("gitcode.com", "GET", "*", "https", 443),
            ("gitcode.com", "POST", "*", "https", 443),
            ("api.gitcode.com", "GET", "*", "https", 443),
            ("api.gitcode.com", "POST", "*", "https", 443),
            ("api.gitcode.com", "PUT", "*", "https", 443),
            ("api.gitcode.com", "DELETE", "*", "https", 443),
            ("api.gitcode.com", "PATCH", "*", "https", 443),
            ("objects.gitcode.com", "GET", "*", "https", 443),
            ("objects.gitcode.com", "PUT", "*", "https", 443),
            ("objects.gitcode.com", "POST", "*", "https", 443),
            ("obs.cn-north-4.myhuaweicloud.com", "GET", "*", "https", 443),
            ("obs.cn-north-4.myhuaweicloud.com", "PUT", "*", "https", 443),
            ("obs.cn-north-4.myhuaweicloud.com", "POST", "*", "https", 443),
            ("obs.cn-north-4.myhuaweicloud.com", "DELETE", "*", "https", 443),
            ("api.github.com", "GET", "*", "https", 443),
            ("api.github.com", "POST", "*", "https", 443),
            ("api.github.com", "PUT", "*", "https", 443),
            ("api.github.com", "PATCH", "*", "https", 443),
            ("api.github.com", "DELETE", "*", "https", 443),
            ("pypi.org", "GET", "*", "https", 443),
            ("pypi.org", "POST", "*", "https", 443),
            ("files.pythonhosted.org", "GET", "*", "https", 443),
            ("files.pythonhosted.org", "POST", "*", "https", 443),
            ("github.com", "GET", "*", "https", 443),
            ("github.com", "POST", "*", "https", 443),
        ]
        if not _owned_skip("grape_t_engine_sandbox_whitelist", "seed sandbox whitelist"):
            for domain, method, path_prefix, scheme, port in _OFFICIAL_DOMAINS:
                try:
                    from src.kernel.sandbox_uid import new_row_uid as _nru
                    c.execute(
                        "INSERT OR IGNORE INTO grape_t_engine_sandbox_whitelist "
                        "(id, backend_name, domain, method, path_prefix, scheme, port) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (_nru(), "*", domain, method, path_prefix, scheme, port))
                except Exception:
                    pass
        db.commit()


register_migration(
    "202611110007", "issue-sandbox-control-plane-schema", "safe",
    lambda: _migration_sandbox_control_plane_schema(),
    domains=("mgmt",))


def _migration_1208_add_pool_selector(conn=None) -> None:
    conn = conn if conn is not None else db
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        try:
            cols = [r[1] for r in c.execute("PRAGMA table_info(agent_tasks)").fetchall()]
        except Exception:
            cols = []
        if not cols:
            if conn is db:
                log.warning("Issue #1208 迁移：agent_tasks 表不存在，跳过加列（不盖章重试语义交由执行器）")
            return
        if "pool_selector" not in cols:
            _ensure_column(c, "agent_tasks", "pool_selector",
                           _issue_646_column_ddl("TEXT"))
        conn.commit()


register_migration(
    "202611110004", "issue-1208-add-pool-selector", "safe",
    lambda: _migration_1208_add_pool_selector())


def _migration_1208_ensure_backup_table(c) -> str:
    c.execute(
        "CREATE TABLE IF NOT EXISTS devops_pipeline_scene_uid_backup_1208 ("
        "scene_row_id INTEGER PRIMARY KEY, scene_id TEXT NOT NULL, "
        "nodes_json TEXT NOT NULL, backed_up_at TEXT NOT NULL)")
    return "devops_pipeline_scene_uid_backup_1208"


def _migration_1208_backfill_scene_uids(conn=None) -> dict:
    conn = conn if conn is not None else db
    report = {"scenes_total": 0, "scenes_scanned": 0, "upgraded_nodes": 0,
              "upgraded_scenes": [], "dangling": [], "skipped_selector": 0,
              "backup_rows": 0, "ids_retained": True}
    backup_table = ""
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        try:
            rows = c.execute(
                "SELECT id, scene_id, nodes_json FROM devops_pipeline_scene "
                "WHERE is_active=1 ORDER BY id").fetchall()
        except Exception as e:
            log.warning(f"[Issue #1208] T11：devops_pipeline_scene 不可读，跳过回填: {e}")
            if conn is db:
                conn.commit()
            return report
        try:
            backup_table = _migration_1208_ensure_backup_table(c)
        except Exception as e:
            log.warning(f"[Issue #1208] T11：备份表创建失败，中止升格（不裸改）: {e}")
            if conn is db:
                conn.commit()
            return report
        for (row_id, scene_id, nodes_raw) in rows:
            report["scenes_total"] += 1
            if not nodes_raw:
                continue
            try:
                nodes = json.loads(nodes_raw)
            except Exception:
                continue
            if not isinstance(nodes, list):
                continue
            changed = False
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                eids = node.get("engine_runtime_ids") or []
                uids = node.get("engine_runtime_uids") or []
                if (node.get("engine_selector") or {}).get("tags"):
                    report["skipped_selector"] += 1
                    continue
                if uids or not eids:
                    continue
                report["scenes_scanned"] += 1
                resolved = []
                dangling = False
                for eid in eids:
                    try:
                        _r = c.execute(
                            "SELECT engine_uid FROM agent_runtimes WHERE id=?", (int(eid),)).fetchone()
                    except (ValueError, TypeError):
                        _r = None
                    except Exception as e:
                        log.warning(f"[Issue #1208] T11：agent_runtimes 读取失败（按悬空跳过）: {e}")
                        _r = None
                    _uid = (_r[0] or "").strip().lower() if _r else ""
                    if not _uid:
                        dangling = True
                        report["dangling"].append({
                            "scene_id": scene_id, "node": node.get("tag") or node.get("id") or "",
                            "runtime_id": eid,
                            "reason": "engine_row_missing" if _r is None else "engine_uid_null"})
                    else:
                        resolved.append(_uid)
                if dangling:
                    continue
                node["engine_runtime_uids"] = resolved
                changed = True
                report["upgraded_nodes"] += 1
            if changed:
                try:
                    c.execute(
                        f"INSERT OR REPLACE INTO {backup_table} "
                        "(scene_row_id, scene_id, nodes_json, backed_up_at) VALUES (?,?,?,?)",
                        (row_id, scene_id, nodes_raw,
                         _time_mod.strftime("%Y-%m-%dT%H:%M:%SZ", _time_mod.gmtime())))
                    report["backup_rows"] += 1
                except Exception as e:
                    log.warning(f"[Issue #1208] T11：scene 行备份失败（跳过该行不改写）: {e}")
                    continue
                c.execute("UPDATE devops_pipeline_scene SET nodes_json=? WHERE id=?",
                          (json.dumps(nodes, ensure_ascii=False), row_id))
                report["upgraded_scenes"].append(scene_id)
        conn.commit()
    report["report_file"] = _write_uid_migration_report_file(conn, "1208", report)
    log.info(f"[Issue #1208] T11 存量 uid 升格完成：scenes={report['scenes_total']} "
             f"upgraded_nodes={report['upgraded_nodes']} dangling={len(report['dangling'])} "
             f"selector_skipped={report['skipped_selector']} backup_rows={report['backup_rows']} "
             f"ids_retained=True")
    return report


register_migration(
    "202611110005", "issue-1208-backfill-scene-uids", "backfill",
    lambda: _migration_1208_backfill_scene_uids())


def _migration_1208_backfill_derived_agent_tags(conn=None) -> dict:
    conn = conn if conn is not None else db
    report = {"engines_total": 0, "synced": 0, "skipped_unchanged": 0, "errors": 0}
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        try:
            rows = c.execute(
                "SELECT r.id, r.name, r.scene_tags, r.engine_uid, r.runtime_info, "
                "COALESCE(rc.scope,'global') "
                "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                "ORDER BY r.id").fetchall()
        except Exception as e:
            log.warning(f"[Issue #1208] agent_tags backfill：agent_runtimes 不可读，跳过: {e}")
            if conn is db:
                conn.commit()
            return report
        from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags, derive_agent_tags
        for (rid, name, scene_tags, engine_uid, rt_info, cred_scope) in rows:
            report["engines_total"] += 1
            try:
                _et_m = ""
                try:
                    import json as _jm
                    _et_m = (_jm.loads(rt_info or "{}").get("engine_type") or "")
                except Exception:
                    _et_m = ""
                derived = derive_agent_tags(name, cred_scope, scene_tags, engine_type=_et_m)
                existing = [r[0] for r in c.execute(
                    "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                    "AND tag LIKE '%:%'", (rid,)).fetchall()]
                if sorted(existing) == sorted(derived):
                    report["skipped_unchanged"] += 1
                    continue
                sync_derived_agent_tags(c, rid, name, cred_scope, scene_tags, engine_type=_et_m,
                                        engine_uid=engine_uid or "")
                report["synced"] += 1
            except Exception as e:
                report["errors"] += 1
                log.warning(f"[Issue #1208] agent_tags backfill runtime {rid} failed: {e}")
        conn.commit()
    log.info(f"[Issue #1208] 旧/离线引擎派生标签补齐完成：engines={report['engines_total']} "
             f"synced={report['synced']} unchanged={report['skipped_unchanged']} "
             f"errors={report['errors']}")
    return report


register_migration(
    "202611110006", "issue-1208-backfill-derived-agent-tags", "backfill",
    lambda: _migration_1208_backfill_derived_agent_tags())

register_migration(
    "202611182014", "engine-template-binding-widen-3tuple", "safe",
    lambda: _migration_engine_template_binding_widen() or None)


def _migration_engine_template_binding_widen(conn=None) -> dict:
    report = {"action": "skipped", "detail": ""}
    conn = conn if conn is not None else db
    if conn is None:
        report["detail"] = "db not initialized — skip (fresh/test env)"
        return report
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        try:
            rows = c.execute(
                "SELECT index_name FROM information_schema.statistics "
                "WHERE table_schema=DATABASE() AND table_name='grape_t_engine_template_binding' "
                "GROUP BY index_name HAVING COUNT(*)=2 "
                "AND SUM(column_name IN ('provider_id','engine_type'))=2 "
                "AND SUM(column_name='template_id')=0"
            ).fetchall()
        except Exception:
            report["detail"] = "no information_schema (sqlite/fresh) — DDL already 3-tuple"
            return report
        if not rows:
            report["detail"] = "no narrow UNIQUE(provider_id, engine_type) found — already 3-tuple"
            return report
        _idx = rows[0][0]
        try:
            c.execute(f"ALTER TABLE grape_t_engine_template_binding DROP INDEX `{_idx}`")
            c.execute("ALTER TABLE grape_t_engine_template_binding ADD UNIQUE KEY "
                      "`uq_provider_engine_template` (provider_id, engine_type, template_id)")
            conn.commit()
            report.update(action="widened", detail=f"dropped {_idx}, added uq_provider_engine_template")
        except Exception as e:
            conn.rollback()
            raise RuntimeError(f"grape_t_engine_template_binding widen failed: {e}") from e
    log.info(f"[migration 202611160001] grape_t_engine_template_binding widen: {report['action']} ({report['detail']})")
    return report




def _fn_category_dict_and_tags() -> None:
    with db_lock:
        c = db.cursor()
        if not _owned_skip("grape_t_category_dict", "create"):
            c.execute(_CATEGORY_DICT_DDL)
            from src.domains.mgmt.user.db import seed_category_dict
            seed_category_dict()
        for _tbl, _col, _ddl in (
            ("scene_market", "cat_l1_id", "INTEGER DEFAULT 0"),
            ("scene_market", "cat_l2_id", "INTEGER DEFAULT 0"),
        ):
            _ensure_column(c, _tbl, _col, _ddl, strict=True)
        db.commit()
        if not _owned_skip("scene_market", "backfill tags"):
            from src.domains.mgmt.user.db import backfill_scene_market_legacy_tags
            migrated = backfill_scene_market_legacy_tags()
            if migrated:
                log.info(f"202611171846 scene_market.tags 旧逗号串回填 {migrated} 行")


register_migration(
    version="202611171846",
    name="issue2761-category-dict-and-tags",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_category_dict_and_tags,
)


def _fn_skill_classification_columns() -> None:
    with db_lock:
        c = db.cursor()
        for _col, _ddl in (("cat_l1_id", "INTEGER DEFAULT 0"),
                           ("cat_l2_id", "INTEGER DEFAULT 0"),
                           ("tags", "TEXT DEFAULT ''")):
            _ensure_column(c, "skill", _col, _ddl, strict=True)
        db.commit()


def _postcheck_skill_classification_columns() -> list:
    from src.domains.runtime.migrations.skill_detail_tables import (
        verify_skill_classification_columns,
    )
    return verify_skill_classification_columns()


register_migration(
    version="202611210001",
    name="issue2761-skill-classification-columns",
    kind="safe",
    fn=_fn_skill_classification_columns,
    domains=("runtime",),
    post_check=_postcheck_skill_classification_columns,
)



def _fn_category_dict_prefix_and_explicit_ids() -> None:
    with db_lock:
        c = db.cursor()
        legacy_rows: list = []
        try:
            legacy_rows = c.execute(
                "SELECT id, parent_id, level, name, slug, icon, order_num, applies_to, is_active "
                "FROM category_dict").fetchall()
        except Exception:
            legacy_rows = []
        if not _owned_skip("grape_t_category_dict", "create"):
            c.execute(_CATEGORY_DICT_DDL)
        from src.domains.mgmt.user.db import (
            category_dict_seed_id, seed_category_dict)
        if not _owned_skip("grape_t_category_dict", "seed"):
            seed_category_dict()
        db.commit()
        if not legacy_rows:
            return

        from src.domains.mgmt.user.db import _CATEGORY_DICT_SEED as _seed
        _new_by_slug = {}
        for idx, row in enumerate(_seed):
            _new_by_slug[row[3]] = category_dict_seed_id(_seed, idx)
        old_to_new: dict[int, int] = {}
        extra = 900000
        for r in legacy_rows:
            old_id, slug = int(r[0] or 0), str(r[4] or "")
            new_id = _new_by_slug.get(slug)
            if new_id:
                old_to_new[old_id] = new_id
                continue
            extra += 1
            old_to_new[old_id] = extra
            try:
                c.execute(
                    "INSERT OR IGNORE INTO grape_t_category_dict "
                    "(id, parent_id, level, name, slug, icon, order_num, applies_to, is_active) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (extra, int(old_to_new.get(int(r[1] or 0), 0)), int(r[2] or 1), r[3], slug,
                     r[5] or "", int(r[6] or 0), r[7] or "both", int(r[8] or 1)))
            except Exception:
                c.execute(
                    "INSERT IGNORE INTO grape_t_category_dict "
                    "(id, parent_id, level, name, slug, icon, order_num, applies_to, is_active) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (extra, int(old_to_new.get(int(r[1] or 0), 0)), int(r[2] or 1), r[3], slug,
                     r[5] or "", int(r[6] or 0), r[7] or "both", int(r[8] or 1)))
        db.commit()

        for old_id, new_id in old_to_new.items():
            if old_id == new_id:
                continue
            for tbl in ("scene_market", "skill"):
                for col in ("cat_l1_id", "cat_l2_id"):
                    try:
                        c.execute(f"UPDATE {tbl} SET {col}=? WHERE {col}=?", (new_id, old_id))
                    except Exception as e:
                        log.warning(f"202611171845 remap {tbl}.{col} 跳过: {e}")
        db.commit()
        try:
            c.execute("DROP TABLE IF EXISTS category_dict")
            db.commit()
            log.info(f"202611171845 旧 category_dict 已迁移并删除，重映射 {len(old_to_new)} 个 id")
        except Exception as e:
            log.warning(f"202611171845 删除旧 category_dict 失败: {e}")


register_migration(
    version="202611171845",
    name="issue2761-category-dict-prefix-and-explicit-ids",
    kind="safe",
    fn=_fn_category_dict_prefix_and_explicit_ids,
)


def _fn_add_issue_title_fetched_at() -> None:
    with db_lock:
        c = db.cursor()
        if _owned_skip("issue", "ensure column title_fetched_at"):
            return
        _ensure_column(c, "issue", "title_fetched_at", "VARCHAR(64) DEFAULT ''",
                       strict=True)
        db.commit()


register_migration(
    version="202611200006",
    name="issue1089-agent-runtimes-desired-plugins",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_runtimes_desired_plugins_1089,
)


register_migration(
    version="202611170043",
    name="issue2925-issue-title-fetched-at",
    kind="safe",
    fn=_fn_add_issue_title_fetched_at,
)


def _fn_issue3055_ident_schema(conn=None):
    from src.domains.runtime.migrations.issue_ident_columns import (
        IssueIdentColumnsMigration,
    )

    return IssueIdentColumnsMigration(conn=conn or _migration_conn("runtime")).run()


_EXTERNAL_IDENTITY_TOMBSTONES_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_external_identity_tombstones (
  id VARCHAR(36) PRIMARY KEY,
  provider VARCHAR(64) NOT NULL,
  external_id VARCHAR(191) NOT NULL,
  grape_user_id VARCHAR(36) NOT NULL DEFAULT '',
  unbound_at VARCHAR(32) NOT NULL DEFAULT '',
  reason VARCHAR(64) NOT NULL DEFAULT '',
  UNIQUE (provider, external_id)
)
"""


def _fn_issue3054_tombstone_table(conn=None):
    if _owned_skip("grape_t_external_identity_tombstones", "create table"):
        raise _NonOwnerObject("grape_t_external_identity_tombstones 不在本库，由 owner 域执行")

    from src.kernel.session_manager import db as _db
    c = conn.cursor() if conn is not None else _db.cursor()
    c.execute(_EXTERNAL_IDENTITY_TOMBSTONES_DDL)
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uk_ext_tomb_provider_ext "
              "ON grape_t_external_identity_tombstones (provider, external_id)")
    if conn is not None:
        conn.commit()

    import json as _json
    import time as _time

    from src.kernel.id_gen import uuid7_str as _uid

    now = _time.strftime("%Y-%m-%d %H:%M:%S")
    c.execute("SELECT grape_user_id, provider, COALESCE(metadata,'') FROM external_identities "
              "WHERE metadata LIKE '%tombstones%'")
    rows = c.fetchall() or []
    filled = 0
    for grape_user_id, provider, meta in rows:
        try:
            data = _json.loads(meta or "{}")
        except Exception:
            continue
        items = data.get("tombstones") if isinstance(data, dict) else None
        if not isinstance(items, list):
            continue
        for t in items:
            if not isinstance(t, dict):
                continue
            ext = str(t.get("external_id") or "").strip()
            if not ext:
                continue
            c.execute("SELECT 1 FROM grape_t_external_identity_tombstones "
                      "WHERE provider=? AND external_id=?", (provider, ext))
            if c.fetchone():
                continue
            c.execute(
                "INSERT INTO grape_t_external_identity_tombstones "
                "(id, provider, external_id, grape_user_id, unbound_at, reason) "
                "VALUES (?,?,?,?,?,?)",
                (_uid(), provider, ext, str(grape_user_id or ""),
                 str(t.get("unbound_at") or now), str(t.get("reason") or "legacy_backfill")))
            filled += 1
    if conn is not None:
        conn.commit()
    if filled:
        log.info(f"[Issue #3054] 墓碑回填 {filled} 条（metadata → grape_t_external_identity_tombstones）")
    return {"filled": filled}


register_migration(
    version="202611172100",
    name="issue3054-external-identity-tombstones",
    kind="safe",
    fn=_fn_issue3054_tombstone_table,
)

register_migration(
    version="202611172020",
    name="issue3055-issue-ident-schema",
    kind="backfill",
    domains=("runtime",),
    fn=_fn_issue3055_ident_schema,
)


def _migrate_add_org_provision_columns():
    with db_lock:
        c = db.cursor()
        for col, ddl in (
            ("max_repos", "INTEGER DEFAULT 20"),
            ("org_repo_key", "TEXT DEFAULT ''"),
            ("org_scene_id", "TEXT DEFAULT ''"),
            ("provision_status", "TEXT DEFAULT 'none'"),
            ("provision_error", "TEXT DEFAULT ''"),
            ("provisioned_at", "TEXT DEFAULT ''"),
            ("provision_attempt", "TEXT DEFAULT ''"),
        ):
            _ensure_column(c, "organization", col, ddl)
        _ensure_column(c, "managed_repos", "is_org_repo", "INTEGER DEFAULT 0")
        _ensure_column(c, "managed_repos", "linked_by", "TEXT DEFAULT ''")
        _ensure_column(c, "managed_repos", "linked_at", "TEXT DEFAULT ''")
        db.commit()
        log.info("organization provisioning columns ensured")


register_migration(
    version="202611183000",
    name="add-org-provision-columns",
    kind="safe",
    fn=_migrate_add_org_provision_columns,
)


def _migrate_org_dispatch_tables() -> None:
    if _owned_skip("grape_t_org_dispatch", "create table"):
        return
    with db_lock:
        c = db.cursor()
        c.execute(_ORG_DISPATCH_DDL)
        c.execute(_ORG_DISPATCH_TARGET_DDL)
        c.execute(_ORG_DISPATCH_AGGREGATE_DDL)
        c.execute(_ORG_DISPATCH_CLOSURE_DDL)
        c.execute(_ORG_DISPATCH_COMMENT_OUTBOX_DDL)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_org_dispatch_org "
            "ON grape_t_org_dispatch(org_id, created_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_grape_t_org_dispatch_target_dispatch "
            "ON grape_t_org_dispatch_target(dispatch_id, status)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_grape_t_org_dispatch_aggregate_dispatch "
            "ON grape_t_org_dispatch_aggregate(dispatch_id, terminal_status)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_grape_t_org_dispatch_closure_dispatch "
            "ON grape_t_org_dispatch_closure(dispatch_id, revision)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_org_dispatch_outbox_status "
            "ON grape_t_org_dispatch_comment_outbox(status, next_at, created_at)"
        )
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_org_dispatch_idem "
            "ON grape_t_org_dispatch(idempotency_key) WHERE idempotency_key IS NOT NULL"
        )
        db.commit()


register_migration(
    version="202611183001",
    name="create-org-dispatch-tables",
    kind="safe",
    fn=_migrate_org_dispatch_tables,
)


def _fn_add_org_dispatch_idempotency_key() -> None:
    if _owned_skip("grape_t_org_dispatch", "ensure idempotency index"):
        return
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "grape_t_org_dispatch", "idempotency_key", "TEXT DEFAULT NULL", strict=True)
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_org_dispatch_idem "
            "ON grape_t_org_dispatch(idempotency_key) WHERE idempotency_key IS NOT NULL"
        )
        db.commit()


register_migration(
    version="202611183002",
    name="add-org-dispatch-idempotency-key",
    kind="safe",
    fn=_fn_add_org_dispatch_idempotency_key,
)


def _fn_add_org_dispatch_done_when_and_aggregate() -> None:
    if _owned_skip("grape_t_org_dispatch_target", "ensure done_when / aggregate"):
        return
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "grape_t_org_dispatch_target", "done_when",
                       "TEXT NOT NULL DEFAULT 'issue_done'", strict=True)
        c.execute(_ORG_DISPATCH_AGGREGATE_DDL)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_grape_t_org_dispatch_aggregate_dispatch "
            "ON grape_t_org_dispatch_aggregate(dispatch_id, terminal_status)"
        )
        db.commit()


register_migration(
    version="202611183003",
    name="add-org-dispatch-done-when-and-aggregate",
    kind="safe",
    fn=_fn_add_org_dispatch_done_when_and_aggregate,
)


def _fn_migrate_org_scene_type() -> None:
    if _owned_skip("devops_pipeline_scene", "migrate org scene type") or \
            _owned_skip("organization", "read org scene ids"):
        return
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "devops_pipeline_scene", "scene_type",
                       "TEXT DEFAULT 'standard'", allow_copy=True, strict=True)
        db.commit()
    from src.domains.mgmt import public as _mgmt_public

    _mgmt_public.migrate_org_scene_type()


register_migration(
    version="202611183004",
    name="migrate-existing-org-scene-type",
    kind="safe",
    fn=_fn_migrate_org_scene_type,
)


def _fn_migrate_org_scene_vod_node() -> None:
    if _owned_skip("devops_pipeline_scene", "migrate org scene vod node"):
        return
    from src.domains.mgmt import public as _mgmt_public

    _changes = _mgmt_public.migrate_org_scene_vod_node()
    if _changes:
        log.info(f"Migrated {len(_changes)} org scene(s) to 4-node (org_vod) template")
        _audit_ops_event("migrate_org_scene_vod_node", {
            "migration": "202611260001",
            "changed": len(_changes),
            "scenes": _changes,
        })


register_migration(
    version="202611260001",
    name="add-org-vod-node-to-existing-org-scenes",
    kind="safe",
    fn=_fn_migrate_org_scene_vod_node,
)


def _fn_refresh_official_org_scene_template() -> None:
    if _owned_skip("scene_market", "refresh official org scene template"):
        return
    from src.domains.mgmt import public as _mgmt_public

    _pp = os.path.join(_CONFIG_DIR, "pipelines.json")
    _changed = _mgmt_public.refresh_official_org_scene_template(_pp)
    if _changed:
        log.info("Refreshed official org scene template to 4-node pipeline")
        _audit_ops_event("refresh_official_org_scene_template", {
            "migration": "202611260002",
            "changed": _changed,
        })


register_migration(
    version="202611260002",
    name="refresh-official-org-scene-template",
    kind="safe",
    fn=_fn_refresh_official_org_scene_template,
)


def _fn_normalize_org_scene_node_names() -> None:
    if _owned_skip("devops_pipeline_scene", "normalize org scene node names"):
        return
    from src.domains.mgmt import public as _mgmt_public

    _changed = _mgmt_public.normalize_org_scene_node_names()
    if _changed:
        log.info(f"Normalized node labels in {_changed} org scene(s)")
        _audit_ops_event("normalize_org_scene_node_names", {
            "migration": "202611260011",
            "changed": _changed,
        })


register_migration(
    version="202611260011",
    name="normalize-org-scene-node-labels",
    kind="safe",
    fn=_fn_normalize_org_scene_node_names,
)


def _fn_org_dispatch_closure_revision() -> None:
    if _owned_skip("grape_t_org_dispatch", "closure revision / outbox"):
        return
    with db_lock:
        c = db.cursor()
        _ensure_column(
            c, "grape_t_org_dispatch", "revision", "INTEGER NOT NULL DEFAULT 1",
            strict=True,
        )
        _ensure_column(
            c, "grape_t_org_dispatch_target", "revision", "INTEGER NOT NULL DEFAULT 1",
            strict=True,
        )
        c.execute(_ORG_DISPATCH_CLOSURE_DDL)
        c.execute(_ORG_DISPATCH_COMMENT_OUTBOX_DDL)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_grape_t_org_dispatch_closure_dispatch "
            "ON grape_t_org_dispatch_closure(dispatch_id, revision)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_org_dispatch_outbox_status "
            "ON grape_t_org_dispatch_comment_outbox(status, next_at, created_at)"
        )
        try:
            rows = c.execute(
                "SELECT a.dispatch_id, a.terminal_status, a.status, a.seq, "
                "a.comment_posted, a.issue_status, a.error, "
                "COALESCE(d.revision, 1) "
                "FROM grape_t_org_dispatch_aggregate a "
                "JOIN grape_t_org_dispatch d ON d.id=a.dispatch_id "
                "WHERE a.id = (SELECT a2.id FROM grape_t_org_dispatch_aggregate a2 "
                "              WHERE a2.dispatch_id=a.dispatch_id "
                "              ORDER BY a2.created_at DESC, a2.id DESC LIMIT 1)"
            ).fetchall()
        except Exception:
            rows = []
        for r in rows:
            c.execute(
                "INSERT OR IGNORE INTO grape_t_org_dispatch_closure "
                "(id, dispatch_id, revision, terminal_status, status, seq, "
                "comment_posted, issue_status, error) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, str(r[0] or ""), int(r[7] or 1),
                    str(r[1] or ""), str(r[2] or "pending"),
                    int(r[3] or 0), int(r[4] or 0),
                    str(r[5] or ""), str(r[6] or ""),
                ),
            )
        db.commit()


def _post_org_dispatch_closure_revision() -> None:
    if _owned_skip("grape_t_org_dispatch", "check closure revision"):
        return
    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT revision FROM grape_t_org_dispatch LIMIT 1").fetchone()
            c.execute("SELECT revision FROM grape_t_org_dispatch_target LIMIT 1").fetchone()
            c.execute("SELECT revision FROM grape_t_org_dispatch_closure LIMIT 1").fetchone()
            c.execute("SELECT status FROM grape_t_org_dispatch_comment_outbox LIMIT 1").fetchone()
        except Exception as exc:
            raise RuntimeError(
                f"org dispatch closure/outbox schema missing after migration: {exc}") from exc


register_migration(
    version="202611270004",
    name="org-dispatch-closure-revision-and-comment-outbox",
    kind="safe",
    fn=_fn_org_dispatch_closure_revision,
    post_check=_post_org_dispatch_closure_revision,
)


def _fn_org_dispatch_target_sre_skipped() -> None:
    if _owned_skip("grape_t_org_dispatch_target", "add sre_skipped"):
        return
    with db_lock:
        c = db.cursor()
        _ensure_column(
            c, "grape_t_org_dispatch_target", "sre_skipped",
            "INTEGER NOT NULL DEFAULT 0", allow_copy=True, strict=True,
        )
        db.commit()


register_migration(
    version="202611270001",
    name="org-dispatch-skip-terminal-sre",
    kind="safe",
    fn=_fn_org_dispatch_target_sre_skipped,
)




def _fn_org_dispatch_attempt_evidence() -> None:
    cols = (
        ("join_policy", "TEXT NOT NULL DEFAULT 'qa_all_success'"),
        ("attempt_no", "INTEGER NOT NULL DEFAULT 1"),
        ("attempt_started_seq", "INTEGER NOT NULL DEFAULT 0"),
        ("outcome", "TEXT DEFAULT ''"),
        ("failure_class", "TEXT DEFAULT ''"),
        ("evidence_json", "TEXT DEFAULT ''"),
        ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
        ("last_progress_at", "TEXT DEFAULT NULL"),
    )
    with db_lock:
        c = db.cursor()
        for _tbl, _col, _typ in (
            [("grape_t_org_dispatch", "join_policy", "TEXT NOT NULL DEFAULT 'qa_all_success'")]
            + [("grape_t_org_dispatch_target", col, typ) for col, typ in cols if col != "join_policy"]
        ):
            _ensure_column(c, _tbl, _col, _typ, allow_copy=True, strict=True)
        c.execute("UPDATE grape_t_org_dispatch_target SET failure_class='transient' "
                  "WHERE COALESCE(failure_class,'')='' AND status='failed' "
                  "AND error LIKE 'A2A_DISPATCH_FAILED%'")
        c.execute("UPDATE grape_t_org_dispatch_target SET failure_class='timeout' "
                  "WHERE COALESCE(failure_class,'')='' AND status='failed' "
                  "AND error LIKE 'timeout:%'")
        db.commit()


def _post_org_dispatch_attempt_evidence() -> None:
    if _owned_skip("grape_t_org_dispatch", "check attempt evidence"):
        return
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT join_policy FROM grape_t_org_dispatch LIMIT 1").fetchone()
            c.execute(
                "SELECT attempt_no, attempt_started_seq, outcome, failure_class, "
                "evidence_json, retry_count, last_progress_at "
                "FROM grape_t_org_dispatch_target LIMIT 1").fetchone()
        except Exception as exc:
            raise RuntimeError(
                f"org dispatch attempt/evidence schema missing after migration: {exc}"
            ) from exc


register_migration(
    version="202612090004",
    name="org-dispatch-attempt-evidence-join",
    kind="safe",
    fn=_fn_org_dispatch_attempt_evidence,
    post_check=_post_org_dispatch_attempt_evidence,
)


def _fn_add_managed_repo_analysis_branch() -> None:
    if _owned_skip("managed_repos", "add analysis_branch"):
        return
    with db_lock:
        c = db.cursor()
        _ensure_column(
            c, "managed_repos", "analysis_branch", "TEXT DEFAULT ''",
            allow_copy=True, strict=True,
        )
        db.commit()


def _post_add_managed_repo_analysis_branch() -> None:
    if _owned_skip("managed_repos", "check analysis_branch"):
        return
    with db_lock:
        c = db.cursor()
        cols, error = _managed_repos_columns_probe(c)
    if error:
        raise RuntimeError(
            f"managed_repos column probe failed after migration: {error}")
    if "analysis_branch" not in cols:
        raise RuntimeError("managed_repos.analysis_branch missing after migration")


register_migration(
    version="202611260010",
    name="add-managed-repo-analysis-branch",
    kind="safe",
    fn=_fn_add_managed_repo_analysis_branch,
    post_check=_post_add_managed_repo_analysis_branch,
)


def _fn_create_org_context_table() -> None:
    if _owned_skip("grape_t_org_context", "create table"):
        return
    with db_lock:
        c = db.cursor()
        c.execute(_ORG_CONTEXT_DDL)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_org_context_org "
            "ON grape_t_org_context(org_id, kind, lifecycle_status)"
        )
        db.commit()


register_migration(
    version="202611183005",
    name="create-org-context-table",
    kind="safe",
    fn=_fn_create_org_context_table,
)


def _fn_add_org_knowledge_columns() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "agent_shared_knowledge", "lifecycle_status",
                       "TEXT NOT NULL DEFAULT 'draft'", allow_copy=True, strict=True)
        _ensure_column(c, "agent_shared_knowledge", "org_id",
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True, strict=True)
        _ensure_column(c, "agent_shared_knowledge", "kind",
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True, strict=True)
        _ensure_column(c, "agent_shared_knowledge", "tags",
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True, strict=True)
        _ensure_column(c, "agent_shared_knowledge", "applies_to",
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True, strict=True)
        _ensure_column(c, "agent_shared_knowledge", "valid_until",
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True, strict=True)
        _ensure_column(c, "agent_shared_knowledge", "review_interval_days",
                       "INTEGER NOT NULL DEFAULT 0", strict=True)
        _ensure_column(c, "agent_shared_knowledge", "version",
                       "INTEGER NOT NULL DEFAULT 1", strict=True)
        _ensure_column(c, "agent_shared_knowledge", "last_reviewed_at",
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True, strict=True)
        _ensure_column(c, "agent_shared_knowledge", "owner_id",
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True, strict=True)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_ask_org_lifecycle "
            "ON agent_shared_knowledge(org_id, kind, lifecycle_status)"
        )
        db.commit()


register_migration(
    version="202611183006",
    name="add-org-knowledge-columns",
    kind="safe",
    fn=_fn_add_org_knowledge_columns,
)


_ORG_USER_TEXT_COLS = (
    ("grape_t_org_dispatch", "created_by"),
    ("grape_t_org_context", "owner_id"),
    ("grape_t_org_context", "created_by"),
    ("grape_t_org_context", "updated_by"),
    ("agent_shared_knowledge", "owner_id"),
    ("managed_repos", "linked_by"),
)


def _normalize_org_user_text_sqlite(conn) -> int:
    c = conn.cursor()
    changed = 0
    rebuilt = False
    by_table: dict[str, list[str]] = {}
    for table, col in _ORG_USER_TEXT_COLS:
        by_table.setdefault(table, []).append(col)
    for table, cols in by_table.items():
        tcols = c.execute(f"PRAGMA table_info({table})").fetchall()
        if not tcols:
            continue
        decls = {r[1]: (r[2] or "").strip().upper() for r in tcols}
        pending = [col for col in cols
                   if col in decls and decls[col] != "TEXT"]
        if pending:
            _rebuild_table_text_columns(c, table, tcols, tuple(pending))
            rebuilt = True
            tcols = c.execute(f"PRAGMA table_info({table})").fetchall()
        present = {r[1] for r in tcols}
        for col in cols:
            if col not in present:
                continue
            changed += c.execute(
                f"UPDATE {table} SET {col}=CAST({col} AS TEXT) "
                f"WHERE typeof({col})!='text'").rowcount
            changed += c.execute(
                f"UPDATE {table} SET {col}='' WHERE {col}='0'").rowcount
    return -1 if rebuilt else changed


def _widen_mysql_org_user_text() -> int:
    from src.kernel.session_manager import db as _db, db_lock as _db_lock

    nullable = {("managed_repos", "linked_by")}
    changed = 0
    with _db_lock:
        c = _db.cursor()
        for table, col in _ORG_USER_TEXT_COLS:
            row = c.execute(
                "SELECT DATA_TYPE FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (table, col),
            ).fetchone()
            if not row:
                continue
            if str(row[0] or "").lower() in ("varchar", "char", "text", "mediumtext", "longtext"):
                continue
            spec = "VARCHAR(191) DEFAULT ''" if (table, col) in nullable \
                else "VARCHAR(191) NOT NULL DEFAULT ''"
            c.execute(f"ALTER TABLE {table} MODIFY {col} {spec}")
            changed += 1
        if changed:
            _db.commit()
    return changed


def _fn_normalize_org_user_text() -> None:
    from src.kernel.session_manager import (
        _is_mysql_backend,
        db as _db,
        db_lock as _db_lock,
    )

    if any(_owned_skip(t, "normalize org user text") for t, _ in _ORG_USER_TEXT_COLS):
        return
    if _is_mysql_backend():
        _widen_mysql_org_user_text()
        return
    with _db_lock:
        _normalize_org_user_text_sqlite(_db)
        _db.commit()


register_migration(
    version="202611183008",
    name="normalize-org-user-text",
    kind="safe",
    fn=_fn_normalize_org_user_text,
)


def _fn_create_org_context_snapshot() -> None:
    if _owned_skip("grape_t_org_context_snapshot", "create table"):
        return
    with db_lock:
        c = db.cursor()
        c.execute(_ORG_CONTEXT_SNAPSHOT_DDL)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_org_context_snapshot_org_dispatch "
            "ON grape_t_org_context_snapshot(org_id, dispatch_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_org_context_snapshot_demand "
            "ON grape_t_org_context_snapshot(org_id, demand_id)"
        )
        db.commit()


register_migration(
    version="202611183009",
    name="create-org-context-snapshot",
    kind="safe",
    fn=_fn_create_org_context_snapshot,
)


def _fn_add_issue_org_snapshot_column() -> None:
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "issue", "org_context_snapshot_id",
                       "TEXT NOT NULL DEFAULT ''", strict=True, raise_on_guard=True)
        db.commit()


register_migration(
    version="202611183010",
    name="add-issue-org-context-snapshot",
    kind="safe",
    domains=("runtime",),
    fn=_fn_add_issue_org_snapshot_column,
)


def _fn_add_org_repo_create_options() -> None:
    with db_lock:
        c = db.cursor()
        for col, ddl in (
            ("org_repo_provider", "TEXT DEFAULT ''"),
            ("org_repo_owner", "TEXT DEFAULT ''"),
            ("org_repo_name", "TEXT DEFAULT ''"),
            ("org_repo_path", "TEXT DEFAULT ''"),
            ("org_repo_private", "INTEGER DEFAULT 1"),
        ):
            _ensure_column(c, "organization", col, ddl)
        db.commit()


register_migration(
    version="202611183011",
    name="add-org-repo-create-options",
    kind="safe",
    fn=_fn_add_org_repo_create_options,
)


from src.domains.mgmt.migrations.org_repo_create_options import (
    ensure_org_repo_create_columns as _ensure_org_repo_create_columns,
    verify_org_repo_create_columns as _verify_org_repo_create_columns,
)

register_migration(
    version="202611230012",
    name="repair-org-repo-create-options",
    kind="safe",
    domains=("mgmt",),
    fn=_ensure_org_repo_create_columns,
    post_check=_verify_org_repo_create_columns,
)

def _fn_create_org_repo_map_table() -> None:
    if _owned_skip("grape_t_org_repo_map", "create table"):
        return
    from src.domains.mgmt.org_repo_map import ensure_table

    ensure_table()


register_migration(
    version="202611183012",
    name="create-org-repo-map-table",
    kind="safe",
    fn=_fn_create_org_repo_map_table,
)


def _fn_widen_org_issue_ident() -> None:
    from src.kernel.session_manager import _is_mysql_backend

    if not _is_mysql_backend():
        return
    if _owned_skip("grape_t_org_dispatch", "widen org issue ident"):
        return
    with db_lock:
        c = db.cursor()
        _blocked = False
        if not _destructive_ddl(
                c, "ALTER TABLE grape_t_org_dispatch MODIFY COLUMN org_issue_number "
                   "VARCHAR(191) NOT NULL DEFAULT ''", kind_hint="cleanup"):
            _blocked = True
        if not _destructive_ddl(
                c, "ALTER TABLE grape_t_org_dispatch_target MODIFY COLUMN child_issue_number "
                   "VARCHAR(191) DEFAULT ''", kind_hint="cleanup"):
            _blocked = True
        if not _destructive_ddl(
                c, "ALTER TABLE grape_t_org_context_snapshot MODIFY COLUMN demand_id "
                   "VARCHAR(191) NOT NULL DEFAULT ''", kind_hint="cleanup"):
            _blocked = True
        db.commit()
        if _blocked:
            raise RuntimeError(
                "widen-org-issue-ident: MODIFY 被 cleanup 门槛拦下"
                "（本实例版本落后于 meta.min_code_version）→ 本次不盖章，下版本重试")


register_migration(
    version="202611183013",
    name="widen-org-issue-ident",
    kind="safe",
    fn=_fn_widen_org_issue_ident,
)


_CATEGORY_COLUMN_PLANS = (
    ("mgmt", "scene_market",
     (("cat_l1_id", "INTEGER DEFAULT 0"), ("cat_l2_id", "INTEGER DEFAULT 0")),
     ("insight", "runtime")),
)

_SKILL_VIEW_OWNER = "runtime"
_SKILL_VIEW_TABLE = "skill"
_SKILL_VIEW_TARGETS = ("mgmt", "insight")


def _fn_category_columns_repair(owner_domain: str) -> None:
    plan = next((p for p in _CATEGORY_COLUMN_PLANS if p[0] == owner_domain), None)
    if plan is None:
        raise RuntimeError(f"未知属主域: {owner_domain}")
    _dom, table, cols, targets = plan
    with db_lock:
        c = db.cursor()
        for col, ddl in cols:
            _ensure_column(c, table, col, ddl, strict=True, raise_on_guard=True)
        db.commit()
    log.info(f"category_columns_repair({owner_domain}.{table}) 完成（列已就绪；消费域视图由部署步骤重建）")


def _fn_category_columns_repair_mgmt() -> None:
    _fn_category_columns_repair("mgmt")


register_migration(
    version="202611181200",
    name="issue2761-category-columns-repair-mgmt",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_category_columns_repair_mgmt,
)



from src.domains.runtime.migrations.skill_detail_tables import (
    MIGRATION_SCHEMA as _M_SKILL_DETAIL_SCHEMA,
    MIGRATION_BACKFILL as _M_SKILL_DETAIL_BACKFILL,
    MIGRATION_INTRO_OVERRIDE as _M_SKILL_INTRO_OVERRIDE,
    add_skill_custom_vars as _fn_add_skill_custom_vars,
)
register_migration(**_M_SKILL_DETAIL_SCHEMA)
register_migration(**_M_SKILL_DETAIL_BACKFILL)
def _postcheck_skill_custom_vars_column() -> None:
    from src.kernel.session_manager import db as _db

    conn = _migration_conn("runtime", default=_db)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT custom_vars FROM skill WHERE 1=0")
    except Exception as exc:
        raise RuntimeError(
            f"skill.custom_vars 列缺失（迁移未生效，不盖章）: {exc}") from exc


register_migration(
    version="202612070001",
    name="skill-custom-vars-schema",
    kind="safe",
    fn=_fn_add_skill_custom_vars,
    domains=("runtime",),
    post_check=_postcheck_skill_custom_vars_column,
)

from src.domains.mgmt.migrations.category_collapse_dict import MIGRATION as _M_CAT_COLLAPSE_MGMT
register_migration(**_M_CAT_COLLAPSE_MGMT)

from src.domains.runtime.migrations.skill_category_collapse import MIGRATION as _M_CAT_COLLAPSE_RT
register_migration(**_M_CAT_COLLAPSE_RT)

register_migration(**_M_SKILL_INTRO_OVERRIDE)


def _uuid_pk_org_domain_migration():
    from src.api.uuid_pk_migration import UuidPkMigration
    return UuidPkMigration(
        pk_table="organization",
        sqlite_text_affinity_cols=_ORG_TEXT_COLS,
        sentinel_rewrite_cols=_ORG_TEXT_COLS,
        mysql_col_types=_ORG_MYSQL_TEXT_COLS,
        destructive_ddl_hook=_destructive_ddl,
    )


def _fn_normalize_org_domain_text() -> None:
    _uuid_pk_org_domain_migration().run(db)
    bad = _org_columns_not_text(db)
    if bad:
        log.error(f"org domain text normalize 后仍有数值列（'' 哨兵会报 1366）: {bad}")
        raise RuntimeError(
            f"org domain text normalize 未完成：{len(bad)} 列仍非字符串族 {bad}；"
            "本次不盖章，下次启动重试（大表 MODIFY 是 COPY 锁写，需安排低峰/维护窗口）")
    log.info("org domain text normalize 完成（声明式 UuidPkMigration）")


def _fn_normalize_org_domain_text_sqlite() -> None:
    from src.kernel.session_manager import _is_mysql_backend, db as _db
    if _is_mysql_backend():
        return
    _uuid_pk_org_domain_migration().run(_db)


register_migration(
    version="202611183007",
    name="normalize-org-domain-text",
    kind="safe",
    fn=_fn_normalize_org_domain_text_sqlite,
)


register_migration(
    version=_ORG_TEXT_MIGRATION_VERSION,
    name="d105-org-domain-text-normalize",
    kind="safe",
    domains=("mgmt", "runtime"),
    fn=_fn_normalize_org_domain_text,
)


_ORG_TABLE_RENAMES = (
    ("org_dispatch", "grape_t_org_dispatch"),
    ("org_dispatch_target", "grape_t_org_dispatch_target"),
    ("org_dispatch_aggregate", "grape_t_org_dispatch_aggregate"),
    ("org_context_snapshot", "grape_t_org_context_snapshot"),
    ("org_context", "grape_t_org_context"),
    ("org_repo_map", "grape_t_org_repo_map"),
)


def _fn_rename_org_tables_and_uuid_pk() -> None:
    from src.kernel.session_manager import _is_mysql_backend

    mysql = _is_mysql_backend()
    with db_lock:
        c = db.cursor()
        for old, new in _ORG_TABLE_RENAMES:
            if mysql:
                old_ok = c.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (old,)
                ).fetchone()[0]
                new_ok = c.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (new,)
                ).fetchone()[0]
            else:
                old_ok = bool(c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (old,)).fetchone())
                new_ok = bool(c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (new,)).fetchone())
            if old_ok and not new_ok:
                c.execute(f"ALTER TABLE {old} RENAME TO {new}")
                log.info(f"org table rename: {old} -> {new}")
        db.commit()

    from src.api.uuid_pk_migration import UuidPkMigration

    for _old, new in _ORG_TABLE_RENAMES:
        with db_lock:
            _present = _base_table_present(db.cursor(), new)
        if not _present:
            continue
        UuidPkMigration(pk_table=new).run()

    if mysql:
        with db_lock:
            c = db.cursor()
            _blocked = False
            for tbl in ("grape_t_org_dispatch_target",
                        "grape_t_org_dispatch_aggregate",
                        "grape_t_org_context_snapshot"):
                if not _destructive_ddl(
                        c, f"ALTER TABLE {tbl} MODIFY COLUMN dispatch_id VARCHAR(36) NOT NULL",
                        kind_hint="cleanup"):
                    _blocked = True
            if not _destructive_ddl(
                    c, "ALTER TABLE issue MODIFY COLUMN org_context_snapshot_id "
                       "VARCHAR(36) NOT NULL DEFAULT ''", kind_hint="cleanup"):
                _blocked = True
            db.commit()
            if _blocked:
                raise RuntimeError(
                    "rename-org-tables-and-uuid-pk: MODIFY 被 cleanup 门槛拦下"
                    "（本实例版本落后于 meta.min_code_version）→ 本次不盖章，下版本重试")
    else:
        with db_lock:
            c = db.cursor()
            info = {r[1]: (r[2] or "").lower()
                    for r in c.execute("PRAGMA table_info(issue)").fetchall()}
            if info.get("org_context_snapshot_id") not in (None, "text"):
                _rebuild_table_text_columns(
                    c, "issue", c.execute("PRAGMA table_info(issue)").fetchall(),
                    ("org_context_snapshot_id",))
                c.execute(runtime_mig.UPDATE_ISSUE_ORG_CONTEXT_SNAPSHOT_ID_SENTINEL)
                db.commit()
                log.info("org uuid-pk: issue.org_context_snapshot_id -> TEXT (SQLite)")


def _fn_add_autopilot_exec_params() -> None:
    try:
        with db_lock:
            c = db.cursor()
            _ensure_column(c, "autopilot_executions", "params_json", "MEDIUMTEXT DEFAULT ''")
            db.commit()
    except Exception as exc:
        log.warning(f"autopilot_executions.params_json ensure skipped: {exc}")


def _fn_seed_org_repo_analyzer_skill() -> None:
    try:
        from src.domains.runtime import public as _rt_public

        _rt_public.seed_official_skill_if_missing(
            "org-repo-analyzer",
            "组织仓库 AI 分析",
            "组织关联仓库的 AI 能力分析（只读，输出结构化摘要并回传平台）",
            "qa",
            "qa/org-repo-analyzer",
        )
    except Exception as exc:
        log.warning(f"seed org-repo-analyzer skill skipped: {exc}")


def _fn_create_org_repo_ai_table() -> None:
    from src.domains.mgmt.schema_ddl import _ORG_REPO_AI_DDL

    with db_lock:
        c = db.cursor()
        c.execute(_ORG_REPO_AI_DDL)
        db.commit()


def _fn_personal_orgs_from_accounts(conn=None):
    from src.domains.mgmt.migrations.personal_org_backfill import (
        migrate_personal_orgs_from_accounts as _impl,
    )

    return _impl(conn)


def _fn_runtime_org_backfill(conn=None):
    from src.domains.runtime.migrations.org_id_backfill import (
        migrate_runtime_org_ids as _impl,
    )

    return _impl(conn)


def _fn_add_platform_ca_bundle() -> None:
    from src.kernel.session_manager import db as _db, db_lock as _lock

    with _lock:
        c = _db.cursor()
        _ensure_column(c, "grape_t_repo_platforms", "ca_bundle",
                       "TEXT NOT NULL DEFAULT ''", allow_copy=True,
                       strict=True, force=True)
        _db.commit()
        cols = {r[1] for r in c.execute("PRAGMA table_info(grape_t_repo_platforms)").fetchall()}
        if "ca_bundle" not in cols:
            raise RuntimeError("grape_t_repo_platforms.ca_bundle missing after migration")


register_migration(
    version="202611243001",
    name="add-platform-ca-bundle",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_add_platform_ca_bundle,
)


def _fn_create_webhook_inbox_table() -> None:
    from src.kernel.session_manager import db as _db, db_lock as _lock

    conn = _migration_conn("runtime", default=_db)
    with (_lock if conn is _db else nullcontext()):
        c = conn.cursor()
        if not _table_present(c, "grape_t_webhook_inbox"):
            c.execute(_WEBHOOK_INBOX_DDL)
        conn.commit()
        if not _table_present(c, "grape_t_webhook_inbox"):
            raise RuntimeError("grape_t_webhook_inbox missing after migration")


register_migration(
    version="202611243002",
    name="create-webhook-inbox-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_create_webhook_inbox_table,
)


def _fn_webhook_inbox_last_error_nullable() -> None:
    from src.kernel.session_manager import db as _db, db_lock as _lock

    conn = _migration_conn("runtime", default=_db)
    with (_lock if conn is _db else nullcontext()):
        c = conn.cursor()
        if not _table_present(c, "grape_t_webhook_inbox"):
            return
        if not _is_base_table(c, "grape_t_webhook_inbox"):
            return
        if not _mysql_backend():
            return
        sql_nullable = (
            "SELECT IS_NULLABLE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='grape_t_webhook_inbox' "
            "AND COLUMN_NAME='last_error'")
        row = c.execute(sql_nullable).fetchone()
        if not row:
            raise RuntimeError("grape_t_webhook_inbox.last_error missing")
        if str(row[0]).upper() == "YES":
            return
        if not _destructive_ddl(
                c, "ALTER TABLE grape_t_webhook_inbox MODIFY last_error MEDIUMTEXT NULL",
                kind_hint="cleanup"):
            raise RuntimeError(
                "webhook inbox last_error 放宽被 cleanup 门槛拦下"
                "（本实例版本落后于 meta.min_code_version）→ 本次不盖章，下版本重试")
        row = c.execute(sql_nullable).fetchone()
        if str((row or [""])[0]).upper() != "YES":
            raise RuntimeError(
                "webhook inbox last_error MODIFY 未生效（仍非空）→ 本次不盖章，下版本重试")
        conn.commit()
        log.info("webhook inbox last_error: TEXT NOT NULL -> MEDIUMTEXT NULL")


register_migration(
    version="202611243003",
    name="webhook-inbox-last-error-nullable",
    kind="safe",
    domains=("runtime",),
    fn=_fn_webhook_inbox_last_error_nullable,
)

register_migration(
    version="202611191120",
    name="create-org-repo-ai-table",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_create_org_repo_ai_table,
)


register_migration(
    version="202611191110",
    name="seed-org-repo-analyzer-skill",
    kind="safe",
    domains=("runtime",),
    fn=_fn_seed_org_repo_analyzer_skill,
)


register_migration(
    version="202611191100",
    name="add-autopilot-execution-params",
    kind="safe",
    domains=("runtime",),
    fn=_fn_add_autopilot_exec_params,
)


register_migration(
    version="202611191000",
    name="rename-org-tables-and-uuid-pk",
    kind="safe",
    domains=("mgmt", "runtime"),
    fn=_fn_rename_org_tables_and_uuid_pk,
)


def _audit_ops_event(event_type: str, detail: dict) -> None:
    try:
        from src.domains.mgmt.public import log_audit
        log_audit(event_type, detail=dict(detail or {}))
    except Exception as e:
        log.warning(f"[audit] {event_type} 写入失败（不影响 DDL）: {e}")


def _fn_session_token_unique_session_key() -> None:
    from src.kernel.session_manager import _is_mysql_backend

    _ddl = "ALTER TABLE session_api_tokens MODIFY session_key VARCHAR(191) NOT NULL"
    _detail = {
        "migration": "202611220005",
        "ddl": _ddl,
        "db": os.environ.get("DEVOPS_DB_NAME", ""),
        "role": os.environ.get("GRAPE_PROCESS_ROLE", ""),
    }
    with db_lock:
        c = db.cursor()
        _ddl_ran = False
        if _is_mysql_backend():
            _audit_ops_event("session_token_key_widen", {**_detail, "phase": "before"})
            if not _destructive_ddl(c, _ddl, kind_hint="cleanup", version="202611220005"):
                db.commit()
                raise RuntimeError(
                    "cleanup gate 未过（本实例版本低于 meta.min_code_version），"
                    "session_key 列宽未对齐，跳过不盖章")
            _ddl_ran = True
        db.commit()
    if _ddl_ran:
        _audit_ops_event("session_token_key_widen", {**_detail, "phase": "after"})
    log.info("session_api_tokens: session_key 列宽对齐 VARCHAR(191)（不建唯一索引、不去重）")



register_migration(
    version="202611220006",
    name="personal-orgs-from-accounts",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_personal_orgs_from_accounts,
)


register_migration(
    version="202611220007",
    name="runtime-org-id-backfill",
    kind="safe",
    domains=("runtime",),
    fn=_fn_runtime_org_backfill,
)


def _patrol_scan_indexes_post_check() -> None:
    from src.domains.runtime.migrations.patrol_scan_indexes import (
        verify_patrol_scan_indexes as _impl,
    )
    _impl()


def _patrol_findings_indexes_post_check() -> None:
    from src.domains.mgmt.migrations.patrol_findings_indexes import (
        verify_patrol_findings_indexes as _impl,
    )
    _impl()


def _fn_patrol_scan_indexes() -> None:
    from src.domains.runtime.migrations.patrol_scan_indexes import (
        ensure_patrol_scan_indexes as _impl,
    )
    _impl()


def _fn_patrol_findings_indexes() -> None:
    from src.domains.mgmt.migrations.patrol_findings_indexes import (
        ensure_patrol_findings_indexes as _impl,
    )
    _impl()


register_migration(
    version="202611231001",
    name="patrol-scan-composite-indexes",
    kind="safe",
    domains=("runtime",),
    fn=_fn_patrol_scan_indexes,
    post_check=_patrol_scan_indexes_post_check,
)


register_migration(
    version="202611231002",
    name="patrol-findings-scan-indexes",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_patrol_findings_indexes,
    post_check=_patrol_findings_indexes_post_check,
)


register_migration(
    version="202611220005",
    name="session-token-key-column-width",
    kind="cleanup",
    domains=("mgmt",),
    fn=_fn_session_token_unique_session_key,
)


def _fn_table_ownership_copy_audit() -> None:
    from src.kernel import table_ownership as _own

    try:
        row = db.execute("SELECT DATABASE()").fetchone()
        dbname = str((row[0] if row else "") or "")
    except Exception as e:
        log.debug(f"[TABLE_OWNERSHIP_AUDIT] skip: {e}")
        return
    dom = _own._domain_from(dbname)
    if not dom:
        log.debug(f"[TABLE_OWNERSHIP_AUDIT] skip {dbname or '?'}: 判不出域，不做跨域副本审计")
        return
    try:
        items = _own.audit_foreign_copies(db, dbname, strict=True)
    except Exception as e:
        log.warning(f"[TABLE_OWNERSHIP_AUDIT] 无法审计 {dbname}（不等于干净）: {e}")
        raise
    if not items:
        log.info(f"[TABLE_OWNERSHIP_AUDIT] {dbname} (owner={dom}): clean")
        return
    empty = [i for i in items if i["kind"] == "empty_copy"]
    diverge = [i for i in items if i["kind"] == "divergent_copy"]
    unknown = [i for i in items if i["kind"] == "unknown_rows"]
    log.warning(
        f"[TABLE_OWNERSHIP_AUDIT] {dbname}: 别域副本 {len(items)} 张 "
        f"(空 {len(empty)} / 非空 {len(diverge)} / 行数未知 {len(unknown)})；"
        f"裸 SQL 会读到空表或旧数据且不报错，断言数据面请走 owner 域 public 原语")
    for i in diverge:
        log.warning(
            f"[TABLE_OWNERSHIP_AUDIT] `{i['table']}` owner={i['owner']} 本库 {i['rows']} 行 "
            f"→ 非空副本，可能该部署真源在此，需人工裁决后再迁，禁止自动删")
    for i in unknown:
        log.warning(
            f"[TABLE_OWNERSHIP_AUDIT] `{i['table']}` owner={i['owner']} 行数未知 "
            f"→ 不做任何自动处理（先人工确认）")
    if os.environ.get("GRAPE_TABLE_COPY_CLEANUP", "").strip().lower() in ("1", "true", "on"):
        if not _cleanup_gate_passed():
            raise RuntimeError(
                "cleanup gate 未过（本实例版本低于 meta.min_code_version），"
                "本次不清理副本，跳过不盖章")
        _failed: list[str] = []
        for i in empty:
            _detail = {
                "migration": "202611210005",
                "table": i["table"],
                "owner": i["owner"],
                "rows": i["rows"],
                "db": dbname,
                "role": os.environ.get("GRAPE_PROCESS_ROLE", ""),
            }
            try:
                _audit_ops_event("table_copy_cleanup", {**_detail, "phase": "before"})
                _own.drop_empty_copy(
                    db, i["table"],
                    execute_ddl=lambda ddl: _destructive_ddl(db, ddl, kind_hint="cleanup"))
                _audit_ops_event("table_copy_cleanup", {**_detail, "phase": "after"})
                log.warning(f"[TABLE_COPY_CLEANUP] dropped empty copy `{i['table']}` (owner={i['owner']})")
            except Exception as e:
                _failed.append(f"{i['table']}: {e}")
                log.warning(f"[TABLE_COPY_CLEANUP] skip `{i['table']}`: {e}")
        if _failed:
            raise RuntimeError("table copy cleanup incomplete: " + "; ".join(_failed))


register_migration(
    version="202611210005",
    name="table-ownership-copy-audit",
    kind="cleanup",
    domains=("mgmt", "runtime", "insight"),
    fn=_fn_table_ownership_copy_audit,
)



from src.domains.mgmt.migrations.skill_category_cutover_dict import (
    MIGRATION as _M_SKILL_CUTOVER_DICT,
)
register_migration(**_M_SKILL_CUTOVER_DICT)

from src.domains.runtime.migrations.skill_category_cutover import (
    MIGRATION as _M_SKILL_CUTOVER_MAP,
)
register_migration(**_M_SKILL_CUTOVER_MAP)



from src.domains.mgmt.migrations.autopilot_failure_state import (
    add_failure_state_columns as _fn_autopilot_failure_state_columns,
    verify_failure_state_columns as _post_autopilot_failure_state_columns,
)
register_migration(
    version="202611230003",
    name="autopilot-task-failure-state-columns",
    kind="safe",
    fn=_fn_autopilot_failure_state_columns,
    domains=("mgmt",),
    post_check=_post_autopilot_failure_state_columns,
)

from src.domains.runtime.migrations.autopilot_execution_error_code import (
    add_error_code_column as _fn_autopilot_exec_error_code,
    verify_error_code_column as _post_autopilot_exec_error_code,
)
register_migration(
    version="202611230004",
    name="autopilot-execution-error-code",
    kind="safe",
    fn=_fn_autopilot_exec_error_code,
    domains=("runtime",),
    post_check=_post_autopilot_exec_error_code,
)



from src.domains.mgmt.migrations.skill_category_content_generation_seed import (
    seed_content_generation_category as _fn_seed_content_generation_category,
    verify_content_generation_category as _post_content_generation_category,
)
register_migration(
    version="202611250008",
    name="skill-category-seed-content-generation",
    kind="backfill",
    fn=_fn_seed_content_generation_category,
    domains=("mgmt",),
    post_check=_post_content_generation_category,
)


from src.domains.runtime.migrations.takeover_lease_columns import (
    add_takeover_lease_columns as _fn_takeover_lease_columns,
    verify_takeover_lease_columns as _post_takeover_lease_columns,
)
register_migration(
    version="202611260013",
    name="takeover-lease-generation-columns",
    kind="safe",
    fn=_fn_takeover_lease_columns,
    domains=("runtime",),
    post_check=_post_takeover_lease_columns,
)



from src.domains.mgmt.migrations.autopilot_custom_fields_cleanup import (
    cleanup_invalid_custom_fields as _fn_autopilot_cf_cleanup,
    verify_custom_fields_clean as _post_autopilot_cf_cleanup,
)
register_migration(
    version="202611240001",
    name="autopilot-custom-fields-cleanup",
    kind="cleanup",
    fn=_fn_autopilot_cf_cleanup,
    domains=("mgmt",),
    post_check=_post_autopilot_cf_cleanup,
)



from src.domains.mgmt.migrations.scene_nodes_skill_id_repo_scope import (
    MIGRATION as _M_SCENE_NODES_SKILL_ID_REPO_SCOPE,
)
register_migration(**_M_SCENE_NODES_SKILL_ID_REPO_SCOPE)

from src.domains.mgmt.migrations.scene_skill_pending_repair import (
    repair_scene_user_skill_ids as _fn_scene_skill_pending_repair,
    verify_scene_skill_pending as _post_scene_skill_pending_repair,
)
register_migration(
    version="202611260018",
    name="scene-skill-user-reference-pending-repair",
    kind="backfill",
    fn=_fn_scene_skill_pending_repair,
    domains=("mgmt",),
    post_check=_post_scene_skill_pending_repair,
)

from src.domains.mgmt.migrations.scene_market_detail_v2 import (
    migrate_scene_market_detail as _fn_scene_market_detail_v2,
    verify_scene_market_detail as _post_scene_market_detail_v2,
)
register_migration(
    version="202612100003",
    name="scene-market-intro-practice-reactions",
    kind="safe",
    fn=_fn_scene_market_detail_v2,
    domains=("mgmt",),
    post_check=_post_scene_market_detail_v2,
)

from src.domains.mgmt.migrations.scene_comment_table import (
    create_scene_comment_table as _fn_scene_comment_table,
    verify_scene_comment_table as _post_scene_comment_table,
)
register_migration(
    version="202612140004",
    name="scene-comment-seq-index",
    kind="safe",
    fn=_fn_scene_comment_table,
    domains=("mgmt",),
    post_check=_post_scene_comment_table,
)

from src.domains.runtime.migrations.skill_allow_user_column import (
    add_skill_allow_user_column as _fn_add_skill_allow_user_column,
    verify_skill_allow_user_column as _post_skill_allow_user_column,
)
register_migration(
    version="202611260016",
    name="issue4040-agent-tasks-skill-allow-user",
    kind="safe",
    fn=_fn_add_skill_allow_user_column,
    domains=("runtime",),
    post_check=_post_skill_allow_user_column,
)
from src.domains.mgmt.migrations.external_identities_relation import (
    ensure_identity_relation as _fn_external_identities_relation,
    verify_identity_relation as _post_external_identities_relation,
)
register_migration(
    version="202611230013",
    name="external-identities-relation",
    kind="safe",
    fn=_fn_external_identities_relation,
    domains=("mgmt",),
    post_check=_post_external_identities_relation,
)




from src.domains.mgmt.migrations.feedback_convert_fail_count import (
    add_convert_fail_count_column as _fn_feedback_convert_fail_count,
    verify_convert_fail_count_column as _post_feedback_convert_fail_count,
)
register_migration(
    version="202611240005",
    name="issue3731-user-feedback-convert-fail-count",
    kind="safe",
    fn=_fn_feedback_convert_fail_count,
    domains=("mgmt",),
    post_check=_post_feedback_convert_fail_count,
)

# ===== Issue #7518：user_feedback 表字符集收敛 utf8mb4（反馈原文 CJK 落库为 '?'）=====
# 连接 utf8mb4 + 表 latin1 → 服端把 CJK 转成 0x3F 落库。存量表继承建库默认字符集，
# 本迁移把表转 utf8mb4（SQLite 空操作），与新建表的显式 utf8mb4 口径统一。
from src.domains.mgmt.migrations.feedback_utf8mb4 import (
    convert_user_feedback_utf8mb4 as _fn_feedback_utf8mb4,
    verify_user_feedback_utf8mb4 as _post_feedback_utf8mb4,
)
register_migration(
    version="202612180001",
    name="issue7518-user-feedback-utf8mb4",
    kind="safe",
    fn=_fn_feedback_utf8mb4,
    domains=("mgmt",),
    post_check=_post_feedback_utf8mb4,
)

# ===== Issue #4588：user_feedback 客户端上下文三列（反馈渠道 / 插件版本 / 系统）=====
# 同 #3731/#3773 口径：新列只登记注册式迁移，**不**追加到冻结老轨
# `mgmt/migrations_ddl.py::ALTERS_USER_FEEDBACK_COLUMNS`（只被 _migrate_tables() 消费，
# 已盖 legacy-stamp 的存量库整段不执行 → 读写侧 1054 Unknown column）。
# 版本号取 202611270007：合入 weekly-13 时与主分支 feedback-issue-dedupe-quota（202611270005）
# 撞号，按「现网已执行的保持原号、未上线的顺延」口径改为 007（当日已占 001/003/004/005/006）。
from src.domains.mgmt.migrations.feedback_client_context_columns import (
    add_feedback_client_context_columns as _fn_feedback_client_context_columns,
    verify_feedback_client_context_columns as _post_feedback_client_context_columns,
)
register_migration(
    version="202611270007",
    name="issue4588-user-feedback-client-context-columns",
    kind="safe",
    fn=_fn_feedback_client_context_columns,
    domains=("mgmt",),
    post_check=_post_feedback_client_context_columns,
)

from src.domains.mgmt.migrations.feedback_client_context_indexes import (
    ensure_feedback_client_context_indexes as _fn_feedback_client_context_indexes,
    verify_feedback_client_context_indexes as _post_feedback_client_context_indexes,
)
register_migration(
    version="202611270008",
    name="issue4588-user-feedback-client-context-indexes",
    kind="safe",
    fn=_fn_feedback_client_context_indexes,
    domains=("mgmt",),
    post_check=_post_feedback_client_context_indexes,
)

from src.domains.runtime.migrations.acp_state_db_metrics_columns import (
    add_acp_state_db_metrics_columns as _fn_acp_state_db_metrics_columns,
    verify_acp_state_db_metrics_columns as _post_acp_state_db_metrics_columns,
)
register_migration(
    version="202611240006",
    name="issue3773-acp-state-db-metrics-columns",
    kind="safe",
    fn=_fn_acp_state_db_metrics_columns,
    domains=("runtime",),
    post_check=_post_acp_state_db_metrics_columns,
)

from src.domains.runtime.migrations.tmp_janitor_metrics_columns import (
    add_tmp_janitor_metrics_columns as _fn_tmp_janitor_metrics_columns,
    verify_tmp_janitor_metrics_columns as _post_tmp_janitor_metrics_columns,
)
register_migration(
    version="202611260003",
    name="issue4445-tmp-janitor-metrics-columns",
    kind="safe",
    fn=_fn_tmp_janitor_metrics_columns,
    domains=("runtime",),
    post_check=_post_tmp_janitor_metrics_columns,
)

# Issue #7146：会话临时根空间预检指标列。worker 无 /metrics 端点，回退/高占用/阻断
# 计数必须随心跳落库才能由控制面按 host 转序列（同 #4445/#5370）。
from src.domains.runtime.migrations.session_tmpdir_metrics_columns import (
    add_session_tmpdir_metrics_columns as _fn_session_tmpdir_metrics_columns,
    verify_session_tmpdir_metrics_columns as _post_session_tmpdir_metrics_columns,
)
register_migration(
    version="202612290001",
    name="issue7146-session-tmpdir-metrics-columns",
    kind="safe",
    fn=_fn_session_tmpdir_metrics_columns,
    domains=("runtime",),
    post_check=_post_session_tmpdir_metrics_columns,
)

# Issue #5370（PR #2879 第 4 轮复审 F1）：codearts per-task 目录残留指标列。
# worker 最小依赖不含 prometheus_client（Issue #2923）且无 /metrics 端点——
# 进程内 Gauge 在真实拓扑永不暴露，GrapeCodeartsTasksResidualHigh 永不触发。
# 按 #4445 同型改心跳落库：worker 每轮 sweeper 扫描后随 heartbeat 上报残留
# 目录数/字节数，insight 侧转 grape_node_codearts_tasks_residual_*{host} 序列。
from src.domains.runtime.migrations.codearts_tasks_metrics_columns import (
    add_codearts_tasks_metrics_columns as _fn_codearts_tasks_metrics_columns,
    verify_codearts_tasks_metrics_columns as _post_codearts_tasks_metrics_columns,
)
register_migration(
    version="202612030001",
    name="issue5370-codearts-tasks-metrics-columns",
    kind="safe",
    fn=_fn_codearts_tasks_metrics_columns,
    domains=("runtime",),
    post_check=_post_codearts_tasks_metrics_columns,
)

from src.domains.runtime.migrations.proc_orphan_metrics_columns import (
    add_proc_orphan_metrics_columns as _fn_proc_orphan_metrics_columns,
    verify_proc_orphan_metrics_columns as _post_proc_orphan_metrics_columns,
)
register_migration(
    version="202612160006",
    name="issue6887-proc-orphan-metrics-columns",
    kind="safe",
    fn=_fn_proc_orphan_metrics_columns,
    domains=("runtime",),
    post_check=_post_proc_orphan_metrics_columns,
)

from src.domains.runtime.migrations.vcs_legacy_auth_metrics_columns import (
    add_vcs_legacy_auth_metrics_columns as _fn_vcs_legacy_auth_metrics_columns,
    verify_vcs_legacy_auth_metrics_columns as _post_vcs_legacy_auth_metrics_columns,
)
register_migration(
    version="202612270007",
    name="issue7455-vcs-legacy-auth-metrics-columns",
    kind="safe",
    fn=_fn_vcs_legacy_auth_metrics_columns,
    domains=("runtime",),
    post_check=_post_vcs_legacy_auth_metrics_columns,
)

from src.domains.runtime.migrations.node_metrics_table import (
    MIGRATION as _M_NODE_METRICS,
)
register_migration(**_M_NODE_METRICS)

from src.domains.runtime.migrations.node_disk_capacity_columns import (
    add_node_disk_capacity_columns as _fn_node_disk_capacity_columns,
    verify_node_disk_capacity_columns as _post_node_disk_capacity_columns,
)
register_migration(
    version="202611250015",
    name="issue4374-node-disk-capacity-columns",
    kind="safe",
    fn=_fn_node_disk_capacity_columns,
    domains=("runtime",),
    post_check=_post_node_disk_capacity_columns,
)

from src.domains.runtime.migrations.node_mem_capacity_columns import (
    add_node_mem_capacity_columns as _fn_node_mem_capacity_columns,
    verify_node_mem_capacity_columns as _post_node_mem_capacity_columns,
)
register_migration(
    version="202612260003",
    name="issue4516-node-mem-capacity-columns",
    kind="safe",
    fn=_fn_node_mem_capacity_columns,
    domains=("runtime",),
    post_check=_post_node_mem_capacity_columns,
)

from src.domains.runtime.migrations.worker_max_concurrent_column import (
    add_worker_max_concurrent_column as _fn_worker_max_concurrent_column,
    verify_worker_max_concurrent_column as _post_worker_max_concurrent_column,
)
register_migration(
    version="202612270002",
    name="issue4558-worker-max-concurrent-column",
    kind="safe",
    fn=_fn_worker_max_concurrent_column,
    domains=("runtime",),
    post_check=_post_worker_max_concurrent_column,
)


from src.domains.runtime.migrations.events_cascade_columns import (
    add_events_cascade_columns as _fn_events_cascade_columns,
    verify_events_cascade_columns as _post_events_cascade_columns,
)
register_migration(
    version="202611250001",
    name="events-cascade-compensation-columns",
    kind="safe",
    fn=_fn_events_cascade_columns,
    domains=("runtime",),
    post_check=_post_events_cascade_columns,
)

from src.domains.runtime.migrations.issue_skip_terminal_sre import (
    add_issue_skip_terminal_sre as _fn_issue_skip_terminal_sre,
    verify_issue_skip_terminal_sre as _post_issue_skip_terminal_sre,
)
register_migration(
    version="202611270003",
    name="org-dispatch-issue-skip-terminal-sre",
    kind="safe",
    fn=_fn_issue_skip_terminal_sre,
    domains=("runtime",),
    post_check=_post_issue_skip_terminal_sre,
)

from src.domains.runtime.migrations.agent_runtimes_probe_columns import (
    add_agent_runtimes_probe_columns as _fn_issue4219_probe_columns,
    verify_agent_runtimes_probe_columns as _post_issue4219_probe_columns,
)
register_migration(
    version="202611260007",
    name="issue4219-agent-runtimes-probe-last-ok-at",
    kind="safe",
    fn=_fn_issue4219_probe_columns,
    domains=("runtime",),
    post_check=_post_issue4219_probe_columns,
)


from src.domains.runtime.migrations.events_payload_mediumtext import (
    migrate_events_payload_mediumtext as _fn_events_payload_mediumtext,
    verify_events_payload_mediumtext as _post_events_payload_mediumtext,
)
register_migration(
    version="202611250003",
    name="issue4339-events-payload-mediumtext",
    kind="safe",
    fn=_fn_events_payload_mediumtext,
    domains=("runtime",),
    post_check=_post_events_payload_mediumtext,
)

from src.domains.mgmt.migrations.channel_outbound_card_payload_mediumtext import (
    migrate_channel_outbound_card_payload_mediumtext as _fn_card_payload_mediumtext,
    verify_channel_outbound_card_payload_mediumtext as _post_card_payload_mediumtext,
)
register_migration(
    version="202611250002",
    name="issue4339-channel-outbound-card-payload-mediumtext",
    kind="safe",
    fn=_fn_card_payload_mediumtext,
    domains=("mgmt",),
    post_check=_post_card_payload_mediumtext,
)



REPO_BOT_BACKFILL_VERSION = "202611220001"
REPO_BOT_BACKFILL_NAME = "backfill-repo-bot-token-columns-to-rc"

_REPO_BOT_TOKEN_COLS = ("bot_gitcode_token", "bot_github_token",
                        "bot_gitee_token", "bot_gitlab_token")

_REPO_CRED_COLS = ("bot_gitcode_token", "gitcode_webhook_token",
                   "bot_github_token", "github_webhook_token",
                   "bot_gitee_token", "gitee_webhook_token",
                   "bot_gitlab_token", "gitlab_webhook_token")


def _managed_repos_columns_probe(c) -> "tuple[set[str], str]":
    try:
        from src.kernel.session_manager import _is_mysql_backend

        is_mysql = bool(_is_mysql_backend())
    except Exception:
        is_mysql = False
    if is_mysql:
        try:
            rows = c.execute(
                "SELECT COLUMN_NAME FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='managed_repos'").fetchall()
            return {r[0] for r in rows}, ""
        except Exception as e:
            msg = f"managed_repos column probe failed: {e}"
            log.warning(msg)
            return set(), msg
    try:
        return {r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}, ""
    except Exception as e:
        msg = f"managed_repos column probe failed: {e}"
        log.warning(msg)
        return set(), msg


def _managed_repos_columns(c) -> "set[str]":
    cols, _error = _managed_repos_columns_probe(c)
    return cols


def backfill_repo_credentials_from_columns() -> int:
    from src.kernel.id_gen import uuid7_str

    n = 0
    per_col: dict = {}
    with db_lock:
        c = db.cursor()
        cols = _managed_repos_columns(c)
        if not cols:
            return 0
        for col in _REPO_CRED_COLS:
            if col not in cols:
                per_col[col] = 0
                continue
            cred_type = "bot" if col.startswith("bot_") else "webhook"
            rows = c.execute(mgmt_mig.managed_repos_select_column(col)).fetchall()
            k = 0
            for repo_key, val in rows:
                cur = c.execute(
                    insight_mig.INSERT_IGNORE_GRAPE_T_REPO_CREDENTIALS,
                    (uuid7_str(), repo_key, cred_type, val or ""))
                k += int(getattr(cur, "rowcount", 0) or 0)
            per_col[col] = k
            n += k
        db.commit()
    if n:
        log.info(f"grape_t_repo_credentials backfill of repo-registry columns: "
                 f"{per_col} (rows filled={n})")
    return n


def _rc_bot_repo_keys() -> "set[str]":
    try:
        from src.domains.insight import public as _insight_public

        rows = _insight_public.list_repo_credential_rows()
    except Exception as e:
        log.warning(f"rc bot rows read failed: {e}")
        return set()
    return {r[1] for r in rows if len(r) > 4 and r[2] == "bot" and (r[3] or "")}


def backfill_repo_bot_token_columns_to_rc(dry_run: bool = False) -> dict:
    from src.kernel.id_gen import uuid7_str

    report: dict = {
        "dry_run": bool(dry_run),
        "scanned": 0,
        "would_fill": 0,
        "filled": 0,
        "per_column": {},
        "missing": [],
        "probe_ok": True,
        "error": "",
    }
    try:
        from src.domains.mgmt.user.db import _decrypt_repo_secret, _encrypt_repo_secret
    except Exception as e:
        log.warning(f"bot backfill: crypto import failed, skip: {e}")
        return report

    missing: "list[str]" = []
    seen_missing: set = set()
    rc_bot = _rc_bot_repo_keys()
    with db_lock:
        c = db.cursor()
        cols, probe_error = _managed_repos_columns_probe(c)
        if probe_error:
            report["probe_ok"] = False
            report["error"] = probe_error
            return report
        if not cols:
            return report
        for col in _REPO_BOT_TOKEN_COLS:
            filled_col = 0
            report["per_column"][col] = 0
            if col not in cols:
                continue
            for repo_key, val in c.execute(mgmt_mig.managed_repos_select_column(col)).fetchall():
                report["scanned"] += 1
                if repo_key in rc_bot:
                    continue
                first_seen = repo_key not in seen_missing
                if first_seen:
                    seen_missing.add(repo_key)
                    missing.append(repo_key)
                    report["would_fill"] += 1
                if dry_run or not first_seen:
                    continue
                try:
                    _norm = _encrypt_repo_secret(_decrypt_repo_secret(val or ""))
                except Exception as _de:
                    log.warning(f"bot backfill: decrypt failed for {repo_key}.{col}, "
                                f"raw copy: {_de}")
                    _norm = val or ""
                cur = c.execute(insight_mig.INSERT_IGNORE_GRAPE_T_REPO_CREDENTIALS,
                                (uuid7_str(), repo_key, "bot", _norm))
                wrote = int(getattr(cur, "rowcount", 0) or 0)
                filled_col += wrote
                report["filled"] += wrote
            report["per_column"][col] = filled_col
        if not dry_run:
            db.commit()
        else:
            db.rollback()
    report["missing"] = missing
    if report["filled"]:
        log.info(f"bot credential backfill -> grape_t_repo_credentials: "
                 f"{report['per_column']} (rows filled={report['filled']})")
    return report


def verify_repo_bot_credential_backfill() -> dict:
    report: dict = {"legacy_repos": 0, "rc_bot_rows": 0, "missing": [],
                    "coverage": 1.0, "per_column": {}, "probe_ok": True, "error": ""}
    rc_bot = _rc_bot_repo_keys()
    with db_lock:
        c = db.cursor()
        cols, probe_error = _managed_repos_columns_probe(c)
        if probe_error:
            report["probe_ok"] = False
            report["error"] = probe_error
            report["coverage"] = 0.0
            return report
        if not cols:
            return report
        report["rc_bot_rows"] = len(rc_bot)
        legacy: set = set()
        for col in _REPO_BOT_TOKEN_COLS:
            if col not in cols:
                report["per_column"][col] = 0
                continue
            keys = {r[0] for r in c.execute(mgmt_mig.managed_repos_select_column(col)).fetchall()}
            report["per_column"][col] = len(keys)
            legacy |= keys
        report["legacy_repos"] = len(legacy)
        report["missing"] = sorted(legacy - rc_bot)
    if report["legacy_repos"]:
        report["coverage"] = round(
            1.0 - len(report["missing"]) / float(report["legacy_repos"]), 4)
    return report


def stamp_repo_bot_credential_backfill() -> dict:
    stamped_at = _now_iso()
    with db_lock:
        c = db.cursor()
        existing = c.execute(
            mgmt_mig.SELECT_GRAPE_T_SCHEMA_MIGRATIONS + " WHERE version=?",
            (REPO_BOT_BACKFILL_VERSION,)).fetchone()
        already = existing is not None
        if not already:
            c.execute(
                mgmt_mig.UPSERT_GRAPE_T_SCHEMA_MIGRATIONS,
                (REPO_BOT_BACKFILL_VERSION, REPO_BOT_BACKFILL_NAME, "backfill",
                 stamped_at, 0, _fn_checksum(backfill_repo_bot_token_columns_to_rc)))
        db.commit()
    return {"version": REPO_BOT_BACKFILL_VERSION, "name": REPO_BOT_BACKFILL_NAME,
            "stamped_at": stamped_at, "already": already}


from src.domains.runtime.migrations.backend_health_columns import (
    add_backend_health_columns as _fn_backend_health_columns,
    verify_backend_health_columns as _post_backend_health_columns,
)
register_migration(
    version="202611240008",
    name="backend-capability-circuit-breaker-columns",
    kind="safe",
    fn=_fn_backend_health_columns,
    domains=("runtime",),
    post_check=_post_backend_health_columns,
)

from src.domains.runtime.migrations.session_circuit_columns import (
    add_session_circuit_columns as _fn_session_circuit_columns,
    verify_session_circuit_columns as _post_session_circuit_columns,
)
register_migration(
    version="202611250009",
    name="session-circuit-breaker-provider-columns",
    kind="safe",
    fn=_fn_session_circuit_columns,
    domains=("runtime",),
    post_check=_post_session_circuit_columns,
)

from src.domains.runtime.migrations.credential_circuit_columns import (
    add_credential_circuit_columns as _fn_credential_circuit_columns,
    verify_credential_circuit_columns as _post_credential_circuit_columns,
)
register_migration(
    version="202612240012",
    name="credential-circuit-window-columns",
    kind="safe",
    fn=_fn_credential_circuit_columns,
    domains=("runtime",),
    post_check=_post_credential_circuit_columns,
)


def _index_present(c, table: str, index_name: str) -> bool:
    try:
        if _mysql_backend():
            row = c.execute(
                "SELECT 1 FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? LIMIT 1",
                (table, index_name)).fetchone()
            return bool(row)
        return any(r[1] == index_name
                   for r in c.execute(f"PRAGMA index_list('{table}')").fetchall())
    except Exception as e:
        log.debug(f"_index_present({table}.{index_name}) 探测失败: {e}")
        return False


def _fn_add_agent_tasks_event_seq_status_index() -> None:
    from src.kernel.session_manager import db as _db, db_lock
    conn = _migration_conn("runtime", default=_db)
    with (db_lock if conn is _db else nullcontext()):
        c = conn.cursor()
        if _mysql_backend():
            if not _index_present(c, "agent_tasks", "idx_agent_tasks_event_seq_status"):
                try:
                    c.execute(
                        "CREATE INDEX idx_agent_tasks_event_seq_status "
                        "ON agent_tasks(event_seq, status(191))")
                except Exception as e:
                    if "1061" in str(e) or "already exists" in str(e).lower():
                        log.info("idx_agent_tasks_event_seq_status 已存在（1061），视为建成")
                    else:
                        conn.rollback()
                        raise
        else:
            try:
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_tasks_event_seq_status "
                    "ON agent_tasks(event_seq, status)")
            except Exception:
                conn.rollback()
                raise
        if _index_present(c, "agent_tasks", "idx_agent_tasks_event"):
            try:
                if _mysql_backend():
                    c.execute("DROP INDEX idx_agent_tasks_event ON agent_tasks")
                else:
                    c.execute("DROP INDEX idx_agent_tasks_event")
                log.info("dropped redundant idx_agent_tasks_event（组合索引已覆盖左前缀）")
            except Exception as e:
                log.warning(f"drop redundant idx_agent_tasks_event failed: {e}")
        conn.commit()
def _fn_issue_review_point_columns() -> None:
    from src.kernel.session_manager import db as _db

    conn = _migration_conn("runtime", default=_db)
    c = conn.cursor()
    _ensure_column(c, "issue", "review_points", "TEXT DEFAULT ''", force=True, strict=True)
    _ensure_column(c, "issue", "review_refs", "TEXT DEFAULT ''", force=True, strict=True)
    conn.commit()


register_migration(
    version="202611240009",
    name="add-agent-tasks-event-seq-status-index",
    kind="safe",
    domains=("runtime",),
    fn=_fn_add_agent_tasks_event_seq_status_index,
)

def _fn_create_grape_t_autopilot_payload_guard_table() -> None:
    if _owned_skip("grape_t_autopilot_payload_guard", "create table"):
        return
    conn = _migration_conn("runtime")
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        if not _table_present(c, "grape_t_autopilot_payload_guard"):
            c.execute(_AUTOPILOT_PAYLOAD_GUARD_DDL)
        conn.commit()


def _postcheck_create_grape_t_autopilot_payload_guard_table() -> None:
    if _owned_skip("grape_t_autopilot_payload_guard", "post_check"):
        return
    conn = _migration_conn("runtime")
    cursor = conn.cursor()
    if not _table_present(cursor, "grape_t_autopilot_payload_guard"):
        raise RuntimeError(
            "grape_t_autopilot_payload_guard 缺失（建表迁移未生效，不盖章，下次启动重试）")


register_migration(
    version="202611250004",
    name="create-autopilot-payload-guard-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_create_grape_t_autopilot_payload_guard_table,
    post_check=_postcheck_create_grape_t_autopilot_payload_guard_table,
)


def _migration_202611250013_payload_guard_uuid_pk() -> None:
    from src.domains.runtime.migrations.payload_guard_uuid_pk import migrate

    migrate()


def _postcheck_202611250013_payload_guard_uuid_pk() -> None:
    from src.domains.runtime.migrations.payload_guard_uuid_pk import converged

    converged()


register_migration(
    version="202611250013",
    name="payload-guard-uuid-pk",
    kind="cleanup",
    domains=("runtime",),
    fn=_migration_202611250013_payload_guard_uuid_pk,
    post_check=_postcheck_202611250013_payload_guard_uuid_pk,
)



from src.domains.insight.observability.webhook_rejects import (
    ensure_table as _fn_grape_t_obs_webhook_rejects_table,
    verify_table as _postcheck_grape_t_obs_webhook_rejects_table,
    ensure_time_index as _fn_grape_t_obs_webhook_rejects_time_index,
    verify_time_index as _postcheck_grape_t_obs_webhook_rejects_time_index,
)

register_migration(
    version="202611240016",
    name="create-obs-webhook-rejects-table",
    kind="safe",
    domains=("insight",),
    fn=_fn_grape_t_obs_webhook_rejects_table,
    post_check=_postcheck_grape_t_obs_webhook_rejects_table,
)

register_migration(
    version="202611250006",
    name="obs-webhook-rejects-time-repo-index",
    kind="safe",
    domains=("insight",),
    fn=_fn_grape_t_obs_webhook_rejects_time_index,
    post_check=_postcheck_grape_t_obs_webhook_rejects_time_index,
)



from src.domains.insight.observability.runtime_credential_rejects import (
    ensure_table as _fn_grape_t_obs_runtime_credential_rejects_table,
    verify_table as _postcheck_grape_t_obs_runtime_credential_rejects_table,
    ensure_time_index as _fn_grape_t_obs_runtime_credential_rejects_time_index,
    verify_time_index as _postcheck_grape_t_obs_runtime_credential_rejects_time_index,
)

register_migration(
    version="202611260008",
    name="create-obs-runtime-credential-rejects-table",
    kind="safe",
    domains=("insight",),
    fn=_fn_grape_t_obs_runtime_credential_rejects_table,
    post_check=_postcheck_grape_t_obs_runtime_credential_rejects_table,
)

register_migration(
    version="202611260009",
    name="obs-runtime-credential-rejects-time-dim-index",
    kind="safe",
    domains=("insight",),
    fn=_fn_grape_t_obs_runtime_credential_rejects_time_index,
    post_check=_postcheck_grape_t_obs_runtime_credential_rejects_time_index,
)


def _migration_202611250012_webhook_rejects_uuid_pk() -> None:
    from src.domains.insight.migrations.webhook_rejects_uuid_pk import migrate

    migrate()


def _postcheck_202611250012_webhook_rejects_uuid_pk() -> None:
    from src.domains.insight.migrations.webhook_rejects_uuid_pk import converged

    converged()


register_migration(
    version="202611250012",
    name="webhook-rejects-uuid-pk",
    kind="cleanup",
    domains=("insight",),
    fn=_migration_202611250012_webhook_rejects_uuid_pk,
    post_check=_postcheck_202611250012_webhook_rejects_uuid_pk,
)


register_migration(
    version="202611240012",
    name="issue-review-point-snapshot-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_issue_review_point_columns,
)


def _fn_add_agent_tasks_engine_priorities() -> None:
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "agent_tasks") or not _is_base_table(c, "agent_tasks"):
            log.info("agent_tasks 在本库非基表（视图/缺表），engine_priorities 归属 owner 基表，跳过 ALTER")
            return
        _ensure_column(c, "agent_tasks", "engine_priorities", "TEXT DEFAULT ''",
                       allow_copy=True, strict=True)
        db.commit()


def _postcheck_agent_tasks_engine_priorities() -> None:
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "agent_tasks") or not _is_base_table(c, "agent_tasks"):
            return
        if not _uc_has_column(c, "agent_tasks", "engine_priorities"):
            raise RuntimeError(
                "202611240011 post_check 未收敛：agent_tasks 缺列 engine_priorities"
                "（不盖章，下次启动重试）")
    log.info("202611240011 post_check 通过：agent_tasks.engine_priorities 在位")


register_migration(
    version="202611240011",
    name="issue3564-agent-tasks-engine-priorities",
    kind="safe",
    fn=_fn_add_agent_tasks_engine_priorities,
    domains=("runtime",),
    post_check=_postcheck_agent_tasks_engine_priorities,
)


from src.domains.runtime.migrations.agent_tasks_failure_category import (
    add_agent_tasks_failure_category as _fn_agent_tasks_failure_category,
    verify_agent_tasks_failure_category as _post_agent_tasks_failure_category,
)

register_migration(
    version="202612040004",
    name="issue4888-agent-tasks-failure-category",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_tasks_failure_category,
    post_check=_post_agent_tasks_failure_category,
)

from src.domains.runtime.migrations.release_guard_audit_table import (
    ensure_release_guard_audit_table as _fn_release_guard_audit_table,
    _postcheck_release_guard_audit as _postcheck_release_guard_audit_table,
)

register_migration(
    version="202611260005",
    name="ensure-release-guard-cross-issue-audit",
    kind="safe",
    domains=("runtime",),
    fn=_fn_release_guard_audit_table,
    post_check=_postcheck_release_guard_audit_table,
)

from src.domains.runtime.migrations.release_guard_cross_repo_columns import (
    add_cross_repo_columns as _fn_release_guard_cross_repo_columns,
    verify_cross_repo_columns as _post_release_guard_cross_repo_columns,
)

register_migration(
    version="202612070003",
    name="release-guard-audit-cross-repo-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_release_guard_cross_repo_columns,
    post_check=_post_release_guard_cross_repo_columns,
)


from src.domains.runtime.migrations.task_messages_tool_call_id import (
    add_task_messages_tool_call_id as _fn_task_messages_tool_call_id,
    verify_task_messages_tool_call_id as _post_task_messages_tool_call_id,
)
register_migration(
    version="202611260004",
    name="issue3819-task-messages-tool-call-id",
    kind="safe",
    fn=_fn_task_messages_tool_call_id,
    domains=("runtime",),
    post_check=_post_task_messages_tool_call_id,
)


from src.domains.runtime.migrations.issue_stage_backfill import (
    migrate_issue_stage_backfill as _fn_issue_stage_backfill,
    verify_issue_stage_backfilled as _post_issue_stage_backfill,
)
register_migration(
    version="202611250010",
    name="issue-stage-empty-backfill",
    kind="backfill",
    domains=("runtime",),
    fn=_fn_issue_stage_backfill,
    post_check=_post_issue_stage_backfill,
)

from src.domains.runtime.migrations.issue_synthetic_stage_backfill import (
    backfill_synthetic_stage as _fn_issue_synthetic_stage_backfill,
    verify_synthetic_stage as _post_issue_synthetic_stage_backfill,
)
register_migration(
    version="202611260006",
    name="issue4354-synthetic-stage-backfill",
    kind="safe",
    domains=("runtime",),
    fn=_fn_issue_synthetic_stage_backfill,
    post_check=_post_issue_synthetic_stage_backfill,
)

from src.domains.mgmt.migrations.beta_apply_email_table import (
    ensure_beta_apply_email_table as _fn_beta_apply_email_table,
    verify_beta_apply_email_table as _post_beta_apply_email_table,
)
register_migration(
    version="202611280001",
    name="issue4481-create-beta-apply-email-table",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_beta_apply_email_table,
    post_check=_post_beta_apply_email_table,
)


from src.domains.mgmt.migrations.feedback_issue_quota import (
    ensure_feedback_issue_quota as _fn_feedback_issue_quota,
    verify_feedback_issue_quota as _post_feedback_issue_quota,
)
register_migration(
    version="202611270005",
    name="feedback-issue-dedupe-quota",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_feedback_issue_quota,
    post_check=_post_feedback_issue_quota,
)

def _fn_add_agent_tasks_issue3635_columns() -> None:
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "agent_tasks") or not _is_base_table(c, "agent_tasks"):
            log.info("agent_tasks 在本库非基表（视图/缺表），Issue #3635 列归属 owner 基表，跳过 ALTER")
            return
        _ensure_column(c, "agent_tasks", "serial_wait_since", "TEXT DEFAULT NULL",
                       allow_copy=True, strict=True)
        _ensure_column(c, "agent_tasks", "no_session_redispatch_count", "INTEGER DEFAULT 0",
                       allow_copy=True, strict=True)
        db.commit()


def _postcheck_agent_tasks_issue3635_columns() -> None:
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "agent_tasks") or not _is_base_table(c, "agent_tasks"):
            return
        for _col in ("serial_wait_since", "no_session_redispatch_count"):
            if not _uc_has_column(c, "agent_tasks", _col):
                raise RuntimeError(
                    f"202611260017 post_check 未收敛：agent_tasks 缺列 {_col}"
                    "（不盖章，下次启动重试）")
    log.info("202611260017 post_check 通过：agent_tasks.serial_wait_since / "
             "no_session_redispatch_count 在位")


register_migration(
    version="202611260017",
    name="issue3635-agent-tasks-serial-wait-redispatch",
    kind="safe",
    domains=("runtime",),
    fn=_fn_add_agent_tasks_issue3635_columns,
    post_check=_postcheck_agent_tasks_issue3635_columns,
)


from src.domains.runtime.migrations.model_alignment_columns import (
    add_model_alignment_columns as _fn_model_alignment_columns,
    verify_model_alignment_columns as _post_model_alignment_columns,
)
register_migration(
    version="202611270006",
    name="issue4526-model-alignment-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_model_alignment_columns,
    post_check=_post_model_alignment_columns,
)


from src.domains.runtime.migrations.max_concurrent_source_columns import (
    add_max_concurrent_source_columns as _fn_max_concurrent_source_columns,
    verify_max_concurrent_source_columns as _post_max_concurrent_source_columns,
)
register_migration(
    version="202612040005",
    name="issue4814-max-concurrent-source-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_max_concurrent_source_columns,
    post_check=_post_max_concurrent_source_columns,
)

from src.domains.insight.migrations.track_obs_tables import (
    ensure_track_tables as _fn_ensure_track_tables,
    verify_track_tables as _postcheck_track_tables,
)
register_migration(
    version="202611300010",
    name="track-obs-tables",
    kind="safe",
    domains=("insight",),
    fn=_fn_ensure_track_tables,
    post_check=_postcheck_track_tables,
)


def _fn_add_obs_track_node_kind() -> None:
    from src.domains.insight.track.ddl import TABLE_EVENT

    with db_lock:
        c = db.cursor()
        if not _table_present(c, TABLE_EVENT):
            log.info(f"{TABLE_EVENT} 不在本库，跳过 node_kind 补列（由 202611300010/新装库负责）")
            return
        _ensure_column(c, TABLE_EVENT, "node_kind",
                       "VARCHAR(16) NOT NULL DEFAULT ''", allow_copy=True, strict=True)
        db.commit()


def _postcheck_obs_track_node_kind() -> None:
    from src.domains.insight.track.ddl import TABLE_EVENT

    with db_lock:
        c = db.cursor()
        if not _table_present(c, TABLE_EVENT):
            return
        if not _uc_has_column(c, TABLE_EVENT, "node_kind"):
            raise RuntimeError(
                f"202611300011 post_check 未收敛：{TABLE_EVENT} 缺列 node_kind"
                "（不盖章，下次启动重试）")
    log.info(f"202611300011 post_check 通过：{TABLE_EVENT}.node_kind 在位")


register_migration(
    version="202611300011",
    name="track-node-kind-column",
    kind="safe",
    domains=("insight",),
    fn=_fn_add_obs_track_node_kind,
    post_check=_postcheck_obs_track_node_kind,
)


def _rebuild_column_def_for_comment(row) -> str:
    name, col_type, nullable, default, extra, collation = row
    parts = [f"`{name}`", col_type]
    low = col_type.lower()
    if collation and ("char" in low or "text" in low or low.startswith("enum") or low.startswith("set")):
        parts.append(f"COLLATE {collation}")
    parts.append("NULL" if nullable == "YES" else "NOT NULL")
    extra_u = (extra or "").upper()
    if default is not None:
        d = str(default)
        if "DEFAULT_GENERATED" in extra_u or "(" in d:
            parts.append(f"DEFAULT {d}" if d.startswith("(") and d.endswith(")") else f"DEFAULT ({d})")
        else:
            parts.append("DEFAULT '" + d.replace("'", "''") + "'")
    if "AUTO_INCREMENT" in extra_u:
        parts.append("AUTO_INCREMENT")
    elif "ON UPDATE" in extra_u:
        parts.append(extra_u)
    return " ".join(parts)


def _fn_add_track_column_comments() -> None:
    from src.domains.insight.track.ddl import column_comments
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() != "mysql":
        log.info("202611300012: 非 MySQL 后端（SQLite 无列注释），跳过")
        return
    want = column_comments()
    with db_lock:
        c = db.cursor()
        for table, cols in want.items():
            if not _table_present(c, table):
                log.info(f"202611300012: {table} 不在本库，跳过补注释")
                continue
            c.execute(
                "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA, "
                "COLLATION_NAME, COLUMN_COMMENT FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?",
                (table,),
            )
            rows = {r[0]: tuple(r) for r in c.fetchall()}
            todo = [(n, rows[n]) for n in cols if n in rows and not (rows[n][6] or "").strip()]
            for name, row in todo:
                c.execute(
                    f"ALTER TABLE `{table}` MODIFY COLUMN "
                    f"{_rebuild_column_def_for_comment(row[:6])} "
                    f"COMMENT '{cols[name].replace(chr(39), chr(39) * 2)}'"
                )
            if todo:
                log.info(f"202611300012: {table} 补列注释 {len(todo)} 个")
        db.commit()


def _postcheck_track_column_comments() -> None:
    from src.domains.insight.track.ddl import column_comments
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() != "mysql":
        return
    want = column_comments()
    with db_lock:
        c = db.cursor()
        for table, cols in want.items():
            if not _table_present(c, table):
                continue
            c.execute(
                "SELECT COLUMN_NAME, COLUMN_COMMENT FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?",
                (table,),
            )
            have = {r[0]: (r[1] or "").strip() for r in c.fetchall()}
            missing = [n for n in cols if n in have and not have[n]]
            if missing:
                raise RuntimeError(
                    f"202611300012 post_check 未收敛：{table} 缺列注释 {missing}（不盖章，下次启动重试）")
    log.info("202611300012 post_check 通过：7 张埋点表字段注释齐全")


register_migration(
    version="202611300012",
    name="track-column-comments",
    kind="safe",
    domains=("insight",),
    fn=_fn_add_track_column_comments,
    post_check=_postcheck_track_column_comments,
)


from src.domains.insight.migrations.track_rename_uuid import (
    migrate as _fn_track_rename_uuid,
    converged as _postcheck_track_rename_uuid,
)
register_migration(
    version="202611300013",
    name="track-rename-uuid",
    kind="cleanup",
    domains=("insight",),
    fn=_fn_track_rename_uuid,
    post_check=_postcheck_track_rename_uuid,
)

from src.domains.runtime.migrations.broadcast_enabled_column import (
    add_broadcast_enabled_column as _fn_broadcast_enabled_column,
    verify_broadcast_enabled_column as _post_broadcast_enabled_column,
)
register_migration(
    version="202611280008",
    name="issue5326-broadcast-enabled-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_broadcast_enabled_column,
    post_check=_post_broadcast_enabled_column,
)

from src.domains.runtime.migrations.env_visibility_columns import (
    add_env_visibility_columns as _fn_env_visibility_columns,
    verify_env_visibility_columns as _post_env_visibility_columns,
)
register_migration(
    version="202612120001",
    name="issue6562-env-visibility-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_env_visibility_columns,
    post_check=_post_env_visibility_columns,
)

from src.domains.mgmt.migrations.session_token_revoked_at import (
    add_session_token_revoked_at as _fn_session_token_revoked_at,
    verify_session_token_revoked_at as _post_session_token_revoked_at,
)
register_migration(
    version="202612130001",
    name="issue6562-session-token-revoked-at",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_session_token_revoked_at,
    post_check=_post_session_token_revoked_at,
)

from src.domains.runtime.migrations.probe_reason_column import (
    add_probe_reason_column as _fn_probe_reason_column,
    verify_probe_reason_column as _post_probe_reason_column,
)
register_migration(
    version="202612170001",
    name="issue6758-probe-reason-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_probe_reason_column,
    post_check=_post_probe_reason_column,
)

from src.domains.runtime.migrations.runtime_health_scores_zero_delivery_column import (
    add_runtime_health_scores_zero_delivery_column as _fn_runtime_health_scores_zero_delivery_column,
    verify_runtime_health_scores_zero_delivery_column as _post_runtime_health_scores_zero_delivery_column,
)
register_migration(
    version="202612150001",
    name="issue6864-zero-delivery-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_runtime_health_scores_zero_delivery_column,
    post_check=_post_runtime_health_scores_zero_delivery_column,
)

from src.domains.runtime.migrations.agent_tasks_repo_issue_index import (
    ensure_agent_tasks_repo_issue_index as _fn_agent_tasks_repo_issue_index,
    verify_agent_tasks_repo_issue_index as _post_agent_tasks_repo_issue_index,
)
register_migration(
    version="202612150002",
    name="issue6864-agent-tasks-repo-issue-index",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_tasks_repo_issue_index,
    post_check=_post_agent_tasks_repo_issue_index,
)

from src.domains.runtime.migrations.agent_tasks_repo_lower_index import (
    ensure_agent_tasks_repo_lower_index as _fn_agent_tasks_repo_lower_index,
    verify_agent_tasks_repo_lower_index as _post_agent_tasks_repo_lower_index,
)
register_migration(
    version="202612170008",
    name="issue7246-agent-tasks-repo-lower-index",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_tasks_repo_lower_index,
    post_check=_post_agent_tasks_repo_lower_index,
)

from src.domains.runtime.migrations.chat_plugins_columns import (
    add_chat_plugins_columns as _fn_chat_plugins_columns,
    verify_chat_plugins_columns as _post_chat_plugins_columns,
)
register_migration(
    version="202612040001",
    name="issue5462-chat-plugins-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_chat_plugins_columns,
    post_check=_post_chat_plugins_columns,
)

from src.domains.runtime.migrations.chat_conversation_soft_delete import (
    add_chat_conversation_soft_delete_columns as _fn_chat_conv_soft_delete,
    verify_chat_conversation_soft_delete_columns as _post_chat_conv_soft_delete,
)
register_migration(
    version="202612230001",
    name="issue7374-chat-conversation-soft-delete",
    kind="safe",
    domains=("runtime",),
    fn=_fn_chat_conv_soft_delete,
    post_check=_post_chat_conv_soft_delete,
)

from src.domains.mgmt.migrations.plugin_registry_scope import (
    add_plugin_registry_scope as _fn_plugin_registry_scope,
    verify_plugin_registry_scope as _post_plugin_registry_scope,
)
register_migration(
    version="202612040006",
    name="issue5509-plugin-registry-scope",
    kind="cleanup",
    domains=("mgmt",),
    fn=_fn_plugin_registry_scope,
    post_check=_post_plugin_registry_scope,
)

from src.domains.runtime.migrations.sandbox_queue_state_columns import (
    add_sandbox_queue_state_columns as _fn_sandbox_queue_state_columns,
    verify_sandbox_queue_state_columns as _post_sandbox_queue_state_columns,
)
register_migration(
    version="202612020003",
    name="issue5400-sandbox-queue-state-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_sandbox_queue_state_columns,
    post_check=_post_sandbox_queue_state_columns,
)

from src.domains.runtime.migrations.pool_explicit_column import (
    add_pool_explicit_column as _fn_pool_explicit_column,
    verify_pool_explicit_column as _post_pool_explicit_column,
)
register_migration(
    version="202612040002",
    name="issue5978-pool-explicit-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_pool_explicit_column,
    post_check=_post_pool_explicit_column,)

def _fn_create_pr_issue_auto_close_table() -> None:
    from src.kernel.session_manager import db as _db

    conn = _migration_conn("runtime", default=_db)
    c = conn.cursor()
    c.execute(_PR_ISSUE_AUTO_CLOSE_DDL)
    conn.commit()
    log.info("Ensured table grape_t_pr_issue_auto_close (Issue #6102)")


def _postcheck_create_pr_issue_auto_close_table() -> None:
    from src.kernel.session_manager import db as _db

    conn = _migration_conn("runtime", default=_db)
    cursor = conn.cursor()
    if not _table_present(cursor, "grape_t_pr_issue_auto_close"):
        raise RuntimeError(
            "grape_t_pr_issue_auto_close 缺失（建表迁移未生效，不盖章，下次启动重试）")


register_migration(
    version="202612060001",
    name="issue6102-pr-issue-auto-close-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_create_pr_issue_auto_close_table,
    post_check=_postcheck_create_pr_issue_auto_close_table,)

def _fn_create_folded_terminal_table() -> None:
    from src.kernel.session_manager import db as _db

    conn = _migration_conn("runtime", default=_db)
    c = conn.cursor()
    c.execute(_FOLDED_TERMINAL_DDL)
    conn.commit()
    log.info("Ensured table grape_t_folded_terminal (Issue #2075)")


def _postcheck_create_folded_terminal_table() -> None:
    from src.kernel.session_manager import db as _db

    conn = _migration_conn("runtime", default=_db)
    cursor = conn.cursor()
    if not _table_present(cursor, "grape_t_folded_terminal"):
        raise RuntimeError(
            "grape_t_folded_terminal 缺失（建表迁移未生效，不盖章，下次启动重试）")


register_migration(
    version="202612140001",
    name="issue2075-folded-terminal-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_create_folded_terminal_table,
    post_check=_postcheck_create_folded_terminal_table,)
from src.domains.mgmt.migrations.org_repo_sync_table import (
    ensure_org_repo_sync_table as _fn_create_org_repo_sync_table,
    verify_org_repo_sync_table as _postcheck_org_repo_sync_table,
)
register_migration(
    version="202612070002",
    name="create-org-repo-sync-table",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_create_org_repo_sync_table,
    post_check=_postcheck_org_repo_sync_table,
)

from src.domains.mgmt.migrations.install_pool_tables import (
    ensure_install_pool_tables as _fn_install_pool_tables,
    verify_install_pool_tables as _post_install_pool_tables,
)
register_migration(
    version="202612070004",
    name="create-install-pool-tables",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_install_pool_tables,
    post_check=_post_install_pool_tables,
)

from src.domains.runtime.migrations.agent_tasks_sandbox_server_url import (
    add_agent_tasks_sandbox_server_url as _fn_agent_tasks_sandbox_server_url,
    verify_agent_tasks_sandbox_server_url as _post_agent_tasks_sandbox_server_url,
)
register_migration(
    version="202612070005",
    name="agent-tasks-sandbox-server-url",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_tasks_sandbox_server_url,
    post_check=_post_agent_tasks_sandbox_server_url,
)

from src.domains.runtime.migrations.agent_tasks_event_seq_domain import (
    add_agent_tasks_event_seq_domain as _fn_agent_tasks_event_seq_domain,
    verify_agent_tasks_event_seq_domain as _post_agent_tasks_event_seq_domain,
)
register_migration(
    version="202612110001",
    name="agent-tasks-event-seq-domain",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_tasks_event_seq_domain,
    post_check=_post_agent_tasks_event_seq_domain,
)

from src.domains.mgmt.migrations.install_host_server_url import (
    ensure_install_host_server_url as _fn_install_host_server_url,
    verify_install_host_server_url as _post_install_host_server_url,
)
register_migration(
    version="202612070006",
    name="add-install-host-server-url",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_install_host_server_url,
    post_check=_post_install_host_server_url,
)

def _fn_create_grape_t_repo_host_failures() -> None:
    with db_lock:
        db.execute(_REPO_HOST_FAILURES_DDL)
        db.commit()


def _postcheck_grape_t_repo_host_failures() -> None:
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "grape_t_repo_host_failures"):
            raise RuntimeError(
                "202611280009 post_check 未收敛：grape_t_repo_host_failures 缺表（不盖章，下次启动重试）")
    log.info("202611280009 post_check 通过：grape_t_repo_host_failures 在位")


register_migration(
    version="202611280009",
    name="issue5472-repo-host-failures",
    kind="safe",
    fn=_fn_create_grape_t_repo_host_failures,
    post_check=_postcheck_grape_t_repo_host_failures,
)
def _fn_rename_repo_host_failures() -> None:
    with db_lock:
        c = db.cursor()
        old = _table_present(c, "repo_host_failures")
        new = _table_present(c, "grape_t_repo_host_failures")
        if old and not new:
            c.execute("ALTER TABLE repo_host_failures RENAME TO "
                      "grape_t_repo_host_failures")
            db.commit()
        elif not old and not new:
            db.execute(_REPO_HOST_FAILURES_DDL)
            db.commit()
        elif old and new:
            raise RuntimeError("202612080001 repo_host_failures 与 "
                               "grape_t_repo_host_failures 并存，需人工对账")


def _postcheck_rename_repo_host_failures() -> None:
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "grape_t_repo_host_failures"):
            raise RuntimeError(
                "202612080001 post_check 未收敛：grape_t_repo_host_failures "
                "缺表（不盖章，下次启动重试）")
    log.info("202612080001 post_check 通过：grape_t_repo_host_failures 在位")


register_migration(
    version="202612080001",
    name="rename-repo-host-failures-table",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_rename_repo_host_failures,
    post_check=_postcheck_rename_repo_host_failures,
)

from src.domains.runtime.migrations.task_commit_bindings_table import (
    create_table as _create_task_commit_bindings_table,
    verify_table as _verify_task_commit_bindings_table,
)
register_migration(
    version="202612080002",
    name="issue6158-task-commit-bindings-table",
    kind="safe",
    fn=_create_task_commit_bindings_table,
    domains=("runtime",),
    post_check=_verify_task_commit_bindings_table,
)

from src.domains.runtime.schema_ddl import (
    _AGENT_TASK_COMMIT_BINDINGS_DDL as _TASK_COMMIT_BINDINGS_DDL,
)


def _fn_rename_task_commit_bindings() -> None:
    with db_lock:
        c = db.cursor()
        old = _table_present(c, "agent_task_commit_bindings")
        new = _table_present(c, "grape_t_task_commit_bindings")
        if old and not new:
            c.execute("ALTER TABLE agent_task_commit_bindings RENAME TO "
                      "grape_t_task_commit_bindings")
            db.commit()
        elif not old and not new:
            db.execute(_TASK_COMMIT_BINDINGS_DDL)
            db.commit()
        elif old and new:
            raise RuntimeError("202612080003 agent_task_commit_bindings 与 "
                               "grape_t_task_commit_bindings 并存，需人工对账")


def _postcheck_rename_task_commit_bindings() -> None:
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "grape_t_task_commit_bindings"):
            raise RuntimeError(
                "202612080003 post_check 未收敛：grape_t_task_commit_bindings "
                "缺表（不盖章，下次启动重试）")
    log.info("202612080003 post_check 通过：grape_t_task_commit_bindings 在位")


register_migration(
    version="202612080003",
    name="rename-task-commit-bindings-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_rename_task_commit_bindings,
    post_check=_postcheck_rename_task_commit_bindings,
)

from src.domains.mgmt.migrations.nickname_override_column import (
    add_nickname_override_column as _fn_nickname_override_column,
    verify_nickname_override_column as _post_nickname_override_column,
)
register_migration(
    version="202612090001",
    name="issue6416-grape-accounts-nickname-override",
    kind="safe",
    fn=_fn_nickname_override_column,
    domains=("mgmt",),
    post_check=_post_nickname_override_column,
)

from src.domains.runtime.migrations.credential_multi_repo_bindings import (
    ensure_credential_repo_bindings as _fn_credential_repo_bindings,
    verify_credential_repo_bindings as _post_credential_repo_bindings,
)
register_migration(
    version="202612100001",
    name="credential-multi-repo-bindings",
    kind="safe",
    domains=("runtime",),
    fn=_fn_credential_repo_bindings,
    post_check=_post_credential_repo_bindings,
)

from src.domains.mgmt.migrations.user_credentials_health_columns import (
    add_credential_health_columns as _fn_credential_health_columns,
    verify_credential_health_columns as _post_credential_health_columns,
)
register_migration(
    version="202612120002",
    name="issue6677-user-credential-health-columns",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_credential_health_columns,
    post_check=_post_credential_health_columns,
)

from src.domains.runtime.migrations.attachments_json_column import (
    add_attachments_json_column as _fn_attachments_json_column,
    verify_attachments_json_column as _post_attachments_json_column,
)
register_migration(
    version="202612090002",
    name="issue4555-attachments-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_attachments_json_column,
    post_check=_post_attachments_json_column,)
from src.domains.runtime.migrations.issue_external_sync import (
    ensure_issue_external_sync_table as _fn_issue_external_sync_table,
    _postcheck_issue_external_sync as _post_issue_external_sync_table,
)
register_migration(
    version="202612070007",
    name="ensure-issue-external-sync-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_issue_external_sync_table,
    post_check=_post_issue_external_sync_table,)

from src.domains.runtime.migrations.agent_tasks_event_seq_unmapped import (
    add_agent_tasks_event_seq_unmapped as _fn_agent_tasks_event_seq_unmapped,
    verify_agent_tasks_event_seq_unmapped as _post_agent_tasks_event_seq_unmapped,
)
from src.domains.mgmt.migrations.user_attribution_pending import (
    ensure_user_attribution_pending_thin as _fn_user_attribution_pending,
    verify_user_attribution_pending_thin as _post_user_attribution_pending,
)
register_migration(
    version="202612160001",
    name="user-attribution-pending-ledger",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_user_attribution_pending,
    post_check=_post_user_attribution_pending,
)

from src.domains.mgmt.migrations.worker_core import (
    converge_worker_core as _fn_worker_core,
    verify_worker_core as _post_worker_core,
)
register_migration(
    version="202612230004",
    name="worker-core-unified-queue",
    kind="backfill",
    domains=("mgmt",),
    fn=_fn_worker_core,
    post_check=_post_worker_core,
)

from src.domains.mgmt.migrations.provider_worker_bindings_backfill import (
    ensure_provider_worker_bindings_backfill as _fn_bindings_backfill,
    verify_provider_worker_bindings_backfill as _post_bindings_backfill,
)
register_migration(
    version="202612250001",
    name="provider-worker-bindings-backfill",
    kind="backfill",
    domains=("mgmt",),
    fn=_fn_bindings_backfill,
    post_check=_post_bindings_backfill,
)

from src.domains.mgmt.migrations.sandbox_template_columns import (  # noqa: E402
    ensure_sandbox_template_columns as _fn_sandbox_template_columns,
    verify_sandbox_template_columns as _post_sandbox_template_columns,
)
register_migration(
    version="202612250008",
    name="sandbox-template-governance-columns-and-guards",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_sandbox_template_columns,
    post_check=_post_sandbox_template_columns,
)
from src.domains.mgmt.migrations.template_governance import (  # noqa: E402
    ensure_template_governance as _fn_template_governance,
    verify_template_governance as _post_template_governance,
)
register_migration(
    version="202612230005",
    name="template-governance-columns-and-uid",
    kind="backfill",
    domains=("mgmt",),
    fn=_fn_template_governance,
    post_check=_post_template_governance,
)
from src.domains.mgmt.migrations.provider_config import (
    ensure_provider_config as _fn_provider_config,
    verify_provider_config as _post_provider_config,
)
register_migration(
    version="202612230006",
    name="provider-config-name-and-validation",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_provider_config,
    post_check=_post_provider_config,
)
from src.domains.mgmt.migrations.binding_repair import (
    ensure_binding_repair as _fn_binding_repair,
    verify_binding_repair as _post_binding_repair,
)
register_migration(
    version="202612230007",
    name="binding-repair-status-unique-lease",
    kind="backfill",
    domains=("mgmt",),
    fn=_fn_binding_repair,
    post_check=_post_binding_repair,
)
from src.domains.mgmt.migrations.legacy_job_retirement import (
    drop_legacy_job_tables as _fn_legacy_job_retirement,
    verify_legacy_job_tables_dropped as _post_legacy_job_retirement,
)
register_migration(
    version="202612230008",
    name="legacy-job-tables-retirement",
    kind="cleanup",
    domains=("mgmt",),
    fn=_fn_legacy_job_retirement,
    post_check=_post_legacy_job_retirement,
)

register_migration(
    version="202612100002",
    name="agent-tasks-event-seq-unmapped",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_tasks_event_seq_unmapped,
    post_check=_post_agent_tasks_event_seq_unmapped,)
from src.domains.runtime.migrations.channel_health_owner_last_ok import (
    add_owner_last_ok_columns as _fn_channel_health_owner_last_ok,
    verify_owner_last_ok_columns as _post_channel_health_owner_last_ok,
)
register_migration(
    version="202612110002",
    name="issue6662-channel-health-owner-last-ok-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_channel_health_owner_last_ok,
    post_check=_post_channel_health_owner_last_ok,)
from src.domains.runtime.migrations.issue_no_dispatch import (
    add_issue_no_dispatch as _fn_issue_no_dispatch,
    verify_issue_no_dispatch as _post_issue_no_dispatch,
)
register_migration(
    version="202612130002",
    name="issue6715-issue-no-dispatch-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_issue_no_dispatch,
    post_check=_post_issue_no_dispatch,)
from src.domains.runtime.migrations.issue_external_sync_no_dispatch import (
    add_external_sync_trigger_pipeline as _fn_external_sync_trigger_pipeline,
    verify_external_sync_trigger_pipeline as _post_external_sync_trigger_pipeline,
)
register_migration(
    version="202612130003",
    name="issue6715-external-sync-trigger-pipeline-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_external_sync_trigger_pipeline,
    post_check=_post_external_sync_trigger_pipeline,)

from src.domains.runtime.migrations.agent_tasks_recovery_attempts import (
    add_recovery_attempts_column as _fn_agent_tasks_recovery_attempts,
    verify_recovery_attempts_column as _post_agent_tasks_recovery_attempts,
)
register_migration(
    version="202612140002",
    name="issue6670-agent-tasks-recovery-attempts",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_tasks_recovery_attempts,
    post_check=_post_agent_tasks_recovery_attempts,
)

from src.domains.runtime.migrations.pr_failure_disposition import (
    create_pr_failure_disposition_table as _fn_pr_failure_disposition,
    verify_pr_failure_disposition_table as _post_pr_failure_disposition,
)
register_migration(
    version="202612160004",
    name="issue6789-pr-failure-disposition-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_pr_failure_disposition,
    post_check=_post_pr_failure_disposition,
)

from src.domains.runtime.migrations.pr_intervention_ticket import (
    create_pr_intervention_ticket_table as _fn_pr_intervention_ticket,
    verify_pr_intervention_ticket_table as _post_pr_intervention_ticket,
)
register_migration(
    version="202612160005",
    name="issue6789-pr-intervention-ticket-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_pr_intervention_ticket,
    post_check=_post_pr_intervention_ticket,
)

from src.domains.runtime.migrations.pr_note_dispatch_dedupe import (
    ensure_pr_note_dispatch_dedupe_table as _fn_pr_note_dispatch_dedupe,
    verify_pr_note_dispatch_dedupe_table as _post_pr_note_dispatch_dedupe,
)
register_migration(
    version="202612170002",
    name="issue6880-pr-note-dispatch-dedupe-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_pr_note_dispatch_dedupe,
    post_check=_post_pr_note_dispatch_dedupe,
)

from src.domains.runtime.migrations.comment_dispatch_ledger import (
    ensure_comment_dispatch_ledger_table as _fn_comment_dispatch_ledger,
    verify_comment_dispatch_ledger_table as _post_comment_dispatch_ledger,
)
register_migration(
    version="202612240013",
    name="issue4133-comment-dispatch-ledger-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_comment_dispatch_ledger,
    post_check=_post_comment_dispatch_ledger,
)

from src.domains.mgmt.migrations.org_context_snapshot_file_table import (
    ensure_org_context_snapshot_file_table as _fn_create_org_context_snapshot_file_table,
    verify_org_context_snapshot_file_table as _postcheck_org_context_snapshot_file_table,
)
register_migration(
    version="202612170004",
    name="create-org-context-snapshot-file-table",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_create_org_context_snapshot_file_table,
    post_check=_postcheck_org_context_snapshot_file_table,
)

from src.domains.insight.migrations.llm_usage_broker_columns import (
    MIGRATION as _M_LLM_USAGE_BROKER_COLS,
)
register_migration(**_M_LLM_USAGE_BROKER_COLS)

from src.domains.insight.observability.broker_ctrl_audit import (
    MIGRATION as _M_LLM_BROKER_CTRL_AUDIT,
)
register_migration(**_M_LLM_BROKER_CTRL_AUDIT)

from src.domains.runtime.llm_broker_settings import (
    ensure_table as _fn_llm_broker_settings_ensure,
    verify_table as _post_llm_broker_settings_verify,
    DDL as _LLM_BROKER_SETTINGS_DDL,
)
register_migration(
    version="202612170005",
    name="llm-broker-settings-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_llm_broker_settings_ensure,
    post_check=_post_llm_broker_settings_verify,
)
from src.domains.runtime.llm_broker_settings import (
    ensure_path_column as _fn_llm_broker_path_ensure,
    verify_path_column as _post_llm_broker_path_verify,
)
register_migration(
    version="202612170006",
    name="llm-broker-dataplane-path-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_llm_broker_path_ensure,
    post_check=_post_llm_broker_path_verify,
)
from src.domains.runtime.llm_broker_settings import (
    drop_probe_column as _fn_llm_broker_probe_drop,
    verify_probe_column_dropped as _post_llm_broker_probe_drop_verify,
)
register_migration(
    version="202612170007",
    name="llm-broker-dataplane-probe-column-drop",
    kind="safe",
    domains=("runtime",),
    fn=_fn_llm_broker_probe_drop,
    post_check=_post_llm_broker_probe_drop_verify,
)
from src.domains.runtime.llm_broker_revocations import (
    MIGRATION as _M_LLM_BROKER_REVOCATIONS,
)
register_migration(**_M_LLM_BROKER_REVOCATIONS)
_NEW_TABLES.extend([
    ("grape_t_llm_broker_settings", _LLM_BROKER_SETTINGS_DDL),
])
from src.domains.runtime.llm_broker_revocations import DDL as _REVOCATIONS_DDL
_NEW_TABLES.append(("grape_t_llm_broker_revocations", _REVOCATIONS_DDL))
from src.domains.runtime.llm_broker_tokens import (
    ensure_table_migration as _fn_llm_broker_tokens_ensure,
    verify_table_migration as _post_llm_broker_tokens_verify,
    DDL as _LLM_BROKER_TOKENS_DDL,
    TABLE as _LLM_BROKER_TOKENS_TABLE,
)
register_migration(
    version="202612210002",
    name="llm-broker-random-token-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_llm_broker_tokens_ensure,
    post_check=_post_llm_broker_tokens_verify,
)
_NEW_TABLES.append((_LLM_BROKER_TOKENS_TABLE, _LLM_BROKER_TOKENS_DDL))
from src.domains.runtime.llm_broker_nodes import (
    ensure_table_migration as _fn_llm_broker_nodes_ensure,
    verify_table_migration as _post_llm_broker_nodes_verify,
    ensure_pending_fp_column as _fn_llm_broker_nodes_pending_fp,
    DDL as _LLM_BROKER_NODES_DDL,
    TABLE as _LLM_BROKER_NODES_TABLE,
)
def ensure_endpoints_column_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime import llm_broker_settings as _s

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        c = conn.cursor()
        _s.ensure_endpoints_column(conn)
        conn.commit()


def verify_endpoints_column_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        c = conn.cursor()
        c.execute("PRAGMA table_info(grape_t_llm_broker_settings)")
        cols = {r[1] for r in c.fetchall()}
        if "allowed_endpoints" not in cols:
            raise RuntimeError("202612240005 post_check 未收敛："
                               "grape_t_llm_broker_settings.allowed_endpoints 缺列")


register_migration(
    version="202612240005",
    name="llm-broker-settings-allowed-endpoints",
    kind="safe",
    domains=("runtime",),
    fn=ensure_endpoints_column_migration,
    post_check=verify_endpoints_column_migration,
)

register_migration(
    version="202612250006",
    name="llm-broker-nodes-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_llm_broker_nodes_ensure,
    post_check=_post_llm_broker_nodes_verify,
)
_NEW_TABLES.append((_LLM_BROKER_NODES_TABLE, _LLM_BROKER_NODES_DDL))


def ensure_node_pending_fp_column_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        _fn_llm_broker_nodes_pending_fp(conn)
        conn.commit()


def verify_node_pending_fp_column_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        c = conn.cursor()
        from src.kernel import ddl_safety as _ddl_safety2
        cols = set(_ddl_safety2.table_columns(c, _LLM_BROKER_NODES_TABLE))
        if "pending_fp_sha256" not in cols:
            raise RuntimeError(
                "202612250007 post_check 未收敛："
                f"{_LLM_BROKER_NODES_TABLE}.pending_fp_sha256 缺列")


register_migration(
    version="202612250007",
    name="llm-broker-nodes-pending-fingerprint-column",
    kind="safe",
    domains=("runtime",),
    fn=ensure_node_pending_fp_column_migration,
    post_check=verify_node_pending_fp_column_migration,
)
def _fn_fill_org_scene_template_nodes() -> None:
    if _owned_skip("devops_pipeline_scene", "fill org scene template nodes"):
        return
    from src.domains.mgmt import public as _mgmt_public

    _changes = _mgmt_public.fill_org_scene_template_nodes()
    if _changes:
        log.info(f"Filled template nodes in {len(_changes)} org scene(s)")
        _audit_ops_event("fill_org_scene_template_nodes", {
            "migration": "202612240010",
            "changed": len(_changes),
            "scenes": _changes,
        })


register_migration(
    version="202612240010",
    name="issue7401-fill-org-scene-template-nodes",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_fill_org_scene_template_nodes,
)
from src.domains.mgmt.migrations.scene_naming_column import (
    add_scene_naming_column as _fn_scene_naming_column,
    verify_scene_naming_column as _post_scene_naming_column,
)
register_migration(
    version="202612270006",
    name="issue8121-scene-naming-column",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_scene_naming_column,
    post_check=_post_scene_naming_column,
)
from src.domains.runtime.migrations.runtime_credentials_device_state import (
    add_runtime_credentials_device_state as _fn_runtime_credentials_device_state,
    verify_runtime_credentials_device_state as _post_runtime_credentials_device_state,
)
register_migration(
    version="202612270005",
    name="issue7160-runtime-credentials-device-state",
    kind="safe",
    domains=("runtime",),
    fn=_fn_runtime_credentials_device_state,
    post_check=_post_runtime_credentials_device_state,
)
from src.domains.mgmt.migrations.context_tables import (
    ensure_context_tables as _fn_context_tables,
    verify_context_tables as _post_context_tables,
)
register_migration(
    version="202612270008",
    name="issue-aci-context-tables",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_context_tables,
    post_check=_post_context_tables,
)
from src.domains.insight.migrations.obs_log_signatures_table import (
    ensure_obs_log_signatures_table as _fn_obs_log_signatures_table,
    verify_obs_log_signatures_table as _post_obs_log_signatures_table,
)
register_migration(
    version="202612270009",
    name="issue-obs-log-signatures-table",
    kind="safe",
    domains=("insight",),
    fn=_fn_obs_log_signatures_table,
    post_check=_post_obs_log_signatures_table,
)


from src.domains.mgmt.migrations.security_keyring_table import (
    ensure_table as _fn_security_keyring_table,
    verify_table as _postcheck_security_keyring_table,
)
register_migration(
    version="202612200001",
    name="create-security-keyring-table",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_security_keyring_table,
    post_check=_postcheck_security_keyring_table,
)
from src.kernel.security_keyring_store import TABLE_DDL as _SECURITY_KEYRING_DDL
_NEW_TABLES.append(("grape_t_security_keyring", _SECURITY_KEYRING_DDL))

from src.domains.runtime.migrations.runtime_credential_max_concurrent import (  # noqa: E402
    add_runtime_credential_max_concurrent as _fn_rt_cred_max_concurrent,
    verify_runtime_credential_max_concurrent as _post_rt_cred_max_concurrent,
)
register_migration(
    version="202612240011",
    name="issue6734-runtime-credential-max-concurrent",
    kind="safe",
    domains=("runtime",),
    fn=_fn_rt_cred_max_concurrent,
    post_check=_post_rt_cred_max_concurrent,
)
from src.domains.runtime.migrations.pr_review_anchor_table import (
    MIGRATION as _M_PR_REVIEW_ANCHOR,
)
register_migration(**_M_PR_REVIEW_ANCHOR)

from src.domains.runtime.migrations.issue_review_pass_record import (
    add_review_pass_record_column as _fn_review_pass_record,
    verify_review_pass_record_column as _post_review_pass_record,
)
register_migration(
    version="202612210003",
    name="issue7074-review-pass-record-column",
    kind="safe",
    domains=("runtime",),
    fn=_fn_review_pass_record,
    post_check=_post_review_pass_record,
)

from src.domains.runtime.migrations.a2a_event_dispatch_dedupe import (
    ensure_a2a_event_dispatch_dedupe_table as _fn_a2a_event_dispatch_dedupe,
    verify_a2a_event_dispatch_dedupe_table as _post_a2a_event_dispatch_dedupe,
)
register_migration(
    version="202612210005",
    name="issue7179-a2a-event-dispatch-dedupe-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_a2a_event_dispatch_dedupe,
    post_check=_post_a2a_event_dispatch_dedupe,
)

from src.domains.runtime.migrations.report_slot import (
    ensure_report_slot_table as _fn_report_slot,
    verify_report_slot_table as _post_report_slot,
)
register_migration(
    version="202612220002",
    name="issue7179-report-slot-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_report_slot,
    post_check=_post_report_slot,
)

from src.domains.runtime.migrations.events_pr_number_column import (
    MIGRATION as _M_EVENTS_PR_NUMBER,
)
register_migration(**_M_EVENTS_PR_NUMBER)



from src.domains.runtime.migrations.opencode_probe_metrics_columns import (
    add_opencode_metrics_columns as _fn_opencode_metrics_columns,
    verify_opencode_metrics_columns as _post_opencode_metrics_columns,
)
register_migration(
    version="202612240002",
    name="issue6708-opencode-probe-metrics-columns",
    kind="safe",
    domains=("runtime",),
    fn=_fn_opencode_metrics_columns,
    post_check=_post_opencode_metrics_columns,
)

from src.domains.insight.migrations.incident_windows import (
    ensure_incident_tables as _fn_ensure_incident_tables,
    verify_incident_tables as _postcheck_incident_tables,
)
register_migration(
    version="202612170009",
    name="issue6809-incident-obs-tables",
    kind="safe",
    domains=("insight",),
    fn=_fn_ensure_incident_tables,
    post_check=_postcheck_incident_tables,
)

from src.domains.runtime.migrations.ensure_branch_guard_lock_tables import (
    MIGRATION as _M_BRANCH_GUARD_LOCK_TABLES,
)
register_migration(**_M_BRANCH_GUARD_LOCK_TABLES)

from src.domains.runtime.migrations.pr_read_ledger import (
    ensure_pr_read_ledger_table as _fn_pr_read_ledger,
    verify_pr_read_ledger_table as _post_pr_read_ledger,
)
register_migration(
    version="202612190005",
    name="issue7549-pr-read-ledger-table",
    kind="safe",
    domains=("runtime",),
    fn=_fn_pr_read_ledger,
    post_check=_post_pr_read_ledger,
)


from src.domains.runtime.pr_subscription_summary import MIGRATION as _M_PR_SUB_SUMMARY
register_migration(**_M_PR_SUB_SUMMARY)
from src.domains.mgmt.migrations.notify_preferences_table import (
    MIGRATION as _M_NOTIFY_PREFERENCES,
)
register_migration(**_M_NOTIFY_PREFERENCES)

from src.domains.mgmt.migrations.audit_sensitive_width import (
    AuditOperatorWidthMigration,
    AuditSensitiveWidthMigration,
    migrate_audit_operator_width,
    migrate_audit_sensitive_width,
)
register_migration(
    version="202612250004",
    name=AuditSensitiveWidthMigration.NAME,
    kind="safe",
    domains=("mgmt",),
    fn=migrate_audit_sensitive_width,
)
register_migration(
    version="202612250005",
    name=AuditOperatorWidthMigration.NAME,
    kind="safe",
    domains=("mgmt",),
    fn=migrate_audit_operator_width,
)


def _fn_create_obs_dashboard_layouts() -> None:
    with db_lock:
        db.execute(_OBS_DASHBOARD_LAYOUTS_DDL)


def _postcheck_create_obs_dashboard_layouts() -> None:
    from src.kernel.session_manager import db as _db
    conn = _migration_conn("insight", default=_db)
    c = conn.cursor()
    if not _table_present(c, "grape_t_obs_dashboard_layouts"):
        raise RuntimeError(
            "202612090005 post_check 未收敛：grape_t_obs_dashboard_layouts 缺表"
            "（不盖章，下次启动重试）")
    log.info("202612090005 post_check 通过：grape_t_obs_dashboard_layouts 在位")


register_migration(
    version="202612090005",
    name="create-obs-dashboard-layouts",
    kind="safe",
    domains=("insight",),
    fn=_fn_create_obs_dashboard_layouts,
    post_check=_postcheck_create_obs_dashboard_layouts,
)

from src.domains.runtime.migrations.agent_tasks_repo_indexes import (
    ensure_agent_tasks_repo_indexes as _fn_agent_tasks_repo_indexes,
    verify_agent_tasks_repo_indexes as _agent_tasks_repo_indexes_post_check,
)
register_migration(
    version="202612260001",
    name="agent-tasks-repo-composite-indexes",
    kind="safe",
    domains=("runtime",),
    fn=_fn_agent_tasks_repo_indexes,
    post_check=_agent_tasks_repo_indexes_post_check,
)

from src.domains.runtime.migrations.event_skipped_lookup_indexes import (
    MIGRATION as _M_EVENT_SKIPPED_LOOKUP_INDEXES,
)
register_migration(**_M_EVENT_SKIPPED_LOOKUP_INDEXES)

from src.domains.runtime.migrations.skill_agent_stats_index import (
    MIGRATION as _M_SKILL_AGENT_STATS_INDEX,
)
register_migration(**_M_SKILL_AGENT_STATS_INDEX)


from src.domains.insight.observability.runtime_credential_tombstones import (
    ensure_table as _fn_grape_t_obs_runtime_credential_tombstones_table,
    verify_table as _postcheck_grape_t_obs_runtime_credential_tombstones_table,
)
register_migration(
    version="202612170003",
    name="issue7375-obs-runtime-credential-tombstones-table",
    kind="safe",
    domains=("insight",),
    fn=_fn_grape_t_obs_runtime_credential_tombstones_table,
    post_check=_postcheck_grape_t_obs_runtime_credential_tombstones_table,
)

from src.domains.insight.public import (
    ensure_runtime_credential_tombstone_scope_columns as _fn_tombstone_scope_columns,
    verify_runtime_credential_tombstone_scope_columns as _post_tombstone_scope_columns,
)
register_migration(
    version="202612180001",
    name="issue7375-obs-runtime-credential-tombstones-scope-columns",
    kind="safe",
    domains=("insight",),
    fn=_fn_tombstone_scope_columns,
    post_check=_post_tombstone_scope_columns,
)

from src.domains.runtime.migrations.account_mirror_tables import (
    MIGRATION as _M_RUNTIME_ACCOUNT_MIRROR_TABLES,
)
register_migration(**_M_RUNTIME_ACCOUNT_MIRROR_TABLES)

from src.domains.insight.migrations.account_mirror_tables import (
    MIGRATION as _M_INSIGHT_ACCOUNT_MIRROR_TABLES,
)
register_migration(**_M_INSIGHT_ACCOUNT_MIRROR_TABLES)


def _fn_resolve_ghost_firing_events_issue4890() -> None:
    from datetime import datetime, timezone
    with db_lock:
        c = db.cursor()
        if not _table_present(c, "obs_alert_events"):
            log.info("obs_alert_events 本库不存在，Issue #4890 幽灵 firing 存量清理跳过")
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        c.execute(
            "UPDATE obs_alert_events SET status='resolved', resolved_at=?"
            " WHERE id IN (1009, 1933, 3350) AND status='firing'",
            (now_iso,))
        db.commit()


def _postcheck_resolve_ghost_firing_events_issue4890() -> None:
    """后置校验：三条目标事件若存在则不得仍 firing（不存在 = 新库/无历史，放行）。"""
    from src.kernel.domain_read import insight_lib
    lib = insight_lib()
    if lib is not None:
        remaining = lib.count_firing_alert_events((1009, 1933, 3350))
    else:
        with db_lock:
            c = db.cursor()
            if not _table_present(c, "obs_alert_events"):
                return
            c.execute("SELECT COUNT(*) FROM obs_alert_events"
                      " WHERE id IN (1009, 1933, 3350) AND status='firing'")
            row = c.fetchone()
            remaining = (row[0] if row else 0) or 0
    if remaining > 0:
        raise RuntimeError(
            "202612270001 post_check 未收敛：alert:1009/1933/3350 仍 firing"
            "（不盖章，下次启动重试）")
    log.info("202612270001 post_check 通过：Issue #4890 幽灵 firing 存量事件已收敛")


register_migration(
    version="202612270001",
    name="issue4890-resolve-ghost-firing-events",
    kind="safe",
    domains=("insight",),
    fn=_fn_resolve_ghost_firing_events_issue4890,
    post_check=_postcheck_resolve_ghost_firing_events_issue4890,
)

from src.domains.insight.migrations.obs_repo_pipeline_snapshot_table import (
    MIGRATION as _M_OBS_REPO_PIPELINE_SNAPSHOT_TABLE,
)
register_migration(**_M_OBS_REPO_PIPELINE_SNAPSHOT_TABLE)

from src.domains.mgmt.migrations.feedback_voice_columns import (
    add_feedback_voice_columns as _fn_feedback_voice_columns,
    verify_feedback_voice_columns as _postcheck_feedback_voice_columns,
)
register_migration(
    version="202612280001",
    name="voice-unified-feedback-columns",
    kind="safe",
    domains=("mgmt",),
    fn=_fn_feedback_voice_columns,
    post_check=_postcheck_feedback_voice_columns,
)
from src.domains.insight.migrations.track_event_contract_version_column import (
    add_track_event_contract_version_column as _fn_track_event_contract_version_column,
    verify_track_event_contract_version_column as _postcheck_track_event_contract_version_column,
)
register_migration(
    version="202612280003",
    name="track-event-contract-version-column",
    kind="safe",
    domains=("insight",),
    fn=_fn_track_event_contract_version_column,
    post_check=_postcheck_track_event_contract_version_column,
)

from src.domains.mgmt.migrations.system_llm_credentials_table import (
    MIGRATION as _M_SYSTEM_LLM_CREDENTIALS,
)
register_migration(**_M_SYSTEM_LLM_CREDENTIALS)

from src.domains.mgmt.migrations.context_scope_indexes import (
    MIGRATION as _M_CONTEXT_SCOPE_INDEXES,
)
register_migration(**_M_CONTEXT_SCOPE_INDEXES)

# ===== Issue #7793：关键字搜索 FTS/FULLTEXT 索引（202612230009）=====
# issues_list / issues_mine 的 q 与 events_search* 的关键字过滤此前走 %kw% LIKE
# 全表扫描；SQLite 建 FTS5 trigram 虚拟表 + 同步触发器，MySQL 建 FULLTEXT 索引，
# 两方言均补 events(repo_key, agent_type, seq) 限定事件检索范围。
from src.domains.runtime.migrations.search_fts_indexes import (  # noqa: E402
    MIGRATION as _M_SEARCH_FTS_INDEXES,
)
register_migration(**_M_SEARCH_FTS_INDEXES)

from src.domains.runtime.migrations.credential_reject_state import (
    MIGRATION as _M_CREDENTIAL_REJECT_STATE,
)
register_migration(**_M_CREDENTIAL_REJECT_STATE)

from src.domains.mgmt.migrations.autopilot_orphan_task_owner import (
    run as _fn_autopilot_orphan_task_owner,
)
register_migration(
    version="202612300002",
    name="issue7130-autopilot-orphan-task-owner-backfill",
    kind="backfill",
    domains=("mgmt",),
    fn=_fn_autopilot_orphan_task_owner,
)

from src.domains.mgmt.migrations.feedback_origin_kind_column import (
    MIGRATION as _M_FEEDBACK_ORIGIN_KIND_COLUMN,
)
register_migration(**_M_FEEDBACK_ORIGIN_KIND_COLUMN)

from src.domains.insight.migrations.track_event_agent_columns import (
    MIGRATION as _M_TRACK_EVENT_AGENT_COLUMNS,
)
register_migration(**_M_TRACK_EVENT_AGENT_COLUMNS)
