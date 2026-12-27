
SELECT_RUNTIME_CREDENTIALS = "SELECT id, owner_name, scope FROM runtime_credentials WHERE org_id='' OR org_id IS NULL"
UPDATE_RUNTIME_CREDENTIALS = "UPDATE runtime_credentials SET org_id=? WHERE id=?"
UPDATE_AGENT_RUNTIMES__MIGRATE_DATA_TO_PERSONAL_ORG = "UPDATE agent_runtimes SET org_id=? WHERE credential_id=?"
SELECT_SKILL__MIGRATE_DATA_TO_PERSONAL_ORG = "SELECT id, owner_id, scope FROM skill WHERE scope='user' AND (org_id='' OR org_id IS NULL)"
UPDATE_SKILL__MIGRATE_DATA_TO_PERSONAL_ORG = "UPDATE skill SET org_id=? WHERE id=?"
SELECT_SKILL__MIGRATE_DATA_TO_PERSONAL_ORG_2 = "SELECT id, owner_id FROM skill WHERE scope='repo' AND (org_id='' OR org_id IS NULL)"
UPDATE_SKILL__MIGRATE_DATA_TO_PERSONAL_ORG_2 = "UPDATE skill SET org_id=? WHERE id=?"

SELECT_AGENT_RUNTIMES = "SELECT id FROM agent_runtimes WHERE lower(name)=? AND scope=? AND owner_id=? LIMIT 1"
UPDATE_AGENT_RUNTIMES = """UPDATE agent_runtimes SET display_name=?, installed=?, cli_path=?, version=?, healthy=?, pip_package=?, updated_at=?
                         WHERE id=? AND (display_name='' OR installed=0 OR cli_path='' OR version='' OR healthy=0 OR pip_package='')"""
INSERT_IGNORE_AGENT_RUNTIMES = "INSERT OR IGNORE INTO agent_runtimes (id, name, display_name, installed, cli_path, version, healthy, pip_package, scope, owner_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)"

SELECT_ISSUE = (
    "SELECT repo_key, issue_number FROM issue WHERE issue_number>0 "
    "GROUP BY repo_key, issue_number HAVING COUNT(*)>1"
)
SELECT_ISSUE__CREATE_INDEXES = "SELECT id, status, updated_at FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id"
DELETE_ISSUE = "DELETE FROM issue WHERE id=?"

SELECT_META = "SELECT value FROM meta WHERE key='seeded_keys'"
UPSERT_META__SEED_FROM_JSON = "INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded_keys', ?)"

INSERT_IGNORE_AGENT_TYPE = (
    "INSERT OR IGNORE INTO agent_type "
    "(agent_type, display_name, description, default_runtime_id, icon, order_num, "
    " subscribe_events, enable) VALUES (?,?,?,0,?,?,?,?)"
)
SELECT_META__FN_SEED_AGENT_TYPES_FROM_CON = "SELECT value FROM meta WHERE key='seeded_keys'"
UPSERT_META__FN_SEED_AGENT_TYPES_FROM_CON = "INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded_keys', ?)"

UPSERT_AGENT_TYPE = "INSERT OR REPLACE INTO agent_type (agent_type, display_name, description, default_runtime_id, icon, order_num, subscribe_events, enable) VALUES (?,?,?,0,?,?,?,?)"

INSERT_IGNORE_SCENE_CATEGORY = "INSERT OR IGNORE INTO scene_category (name, slug, icon, order_num, is_active) VALUES (?,?,?,?,1)"

SELECT_SKILL = "SELECT id FROM skill WHERE skill_name=? AND is_active=1 LIMIT 1"
SELECT_SKILL__INIT_SCENE_SKILL_REF = "SELECT id FROM skill WHERE skill_name=? AND is_active=1 LIMIT 1"

UPDATE_SKILL = "UPDATE skill SET is_featured=1 WHERE skill_name=? AND scope='official'"

SELECT_META__FN_GITHUB_BOT_USERNAME_TO_CA = "SELECT value FROM meta WHERE key='vcs_providers_config'"
UPSERT_META = "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)"

ALTER_GRAPE_T_CREDENTIAL_USAGE_LOG = "ALTER TABLE grape_t_credential_usage_log ADD COLUMN repo_key TEXT DEFAULT ''"

ALTER_ISSUE_STATE = (
    "ALTER TABLE issue_state MODIFY scene_user_id "
    "VARCHAR(36) NOT NULL DEFAULT ''"
)
UPDATE_ISSUE_STATE = "UPDATE issue_state SET scene_user_id='' WHERE scene_user_id='0'"

ALTER_AGENT_RUNTIMES = "ALTER TABLE agent_runtimes ADD COLUMN role_tags TEXT DEFAULT ''"
ALTER_AGENT_RUNTIMES__FN_ADD_AGENT_RUNTIMES_ROLE_T = "ALTER TABLE agent_runtimes ADD COLUMN role_tags TEXT DEFAULT ''"

SELECT_META__GET_META_VALUE_CONN = "SELECT value FROM meta WHERE key=?"

UPSERT_META__SET_META_VALUE_CONN = "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)"

ALTER_TASK_MESSAGES = (
    "ALTER TABLE task_messages ALTER COLUMN created_at SET DEFAULT "
    "(CONCAT(REPLACE(CAST(UTC_TIMESTAMP(6) AS CHAR), ' ', 'T'), '+00:00'))"
)

ALTER_ISSUE = (
    "ALTER TABLE issue ADD COLUMN release_bind_env VARCHAR(64) "
    "AS (NULLIF(release_target_env, '')) STORED"
)

UPDATE_EVENTS = (
    "UPDATE events SET status='pending' "
    "WHERE status='running' AND EXISTS ("
    "  SELECT 1 FROM agent_tasks t WHERE t.event_seq = events.seq AND t.status='queued')"
)
UPDATE_EVENTS__MIGRATE_EVENT_STATUS_PENDING = (
    "UPDATE events SET status='pending' "
    "WHERE status='running' AND (started_at IS NULL OR started_at='') "
    "AND NOT EXISTS (SELECT 1 FROM agent_tasks t WHERE t.event_seq = events.seq) "
    "AND event_type NOT IN ('runtime_retry','runtime_stalled','runtime_blocked','runtime_disposal')"
)

DELETE_CHAT_AGENT_SESSION = (
    "DELETE FROM chat_agent_session "
    "WHERE repo_key='' AND id NOT IN ("
    "  SELECT MIN(id) FROM chat_agent_session WHERE repo_key='' GROUP BY user_id"
    ")"
)

SELECT_META__MIGRATE_KNOWLEDGE_DEDUP_AND = "SELECT value FROM meta WHERE key='issue95_migrate_done'"
UPSERT_META__MIGRATE_KNOWLEDGE_DEDUP_AND = "INSERT OR REPLACE INTO meta (key, value) VALUES ('issue95_migrate_done', '1')"

DELETE_META = "DELETE FROM meta WHERE key='ws_feishu_app_id'"

SELECT_CHAT_AGENT_SESSION__CLEANUP_CHAT_SHARED_WORKER_R = """
                SELECT c.id, c.runtime_id, ar.name
                FROM chat_agent_session c JOIN agent_runtimes ar ON ar.id = c.runtime_id
                WHERE c.repo_key='' AND c.runtime_id>0 AND ar.scope='global' AND ar.credential_id>0
            """
SELECT_AGENT_RUNTIMES__CLEANUP_CHAT_SHARED_WORKER_R = "SELECT id FROM agent_runtimes WHERE lower(name)=? AND credential_id=0 AND installed=1 ORDER BY id LIMIT 1"
UPDATE_CHAT_AGENT_SESSION = "UPDATE chat_agent_session SET runtime_id=? WHERE id=?"

SELECT_META__ALIGN_AGENT_ENABLE = "SELECT COUNT(*) FROM meta WHERE key='enable_aligned'"
UPDATE_DEVOPS_AGENT_SESSION = "UPDATE devops_agent_session SET enable = COALESCE((SELECT enable FROM agent_type WHERE agent_type = devops_agent_session.agent_type), 1)"
UPSERT_META__ALIGN_AGENT_ENABLE = "INSERT OR REPLACE INTO meta (key, value) VALUES ('enable_aligned', '1')"
SQL_AGENT_TYPE = "Aligned existing agent session enable from agent_type defaults"

DROP_CHAT_AGENT_SESSION = "DROP TABLE chat_agent_session"

DELETE_AGENT_RUNTIMES = """
        DELETE FROM agent_runtimes
        WHERE credential_id=0 AND id NOT IN (
            SELECT MIN(id) FROM agent_runtimes WHERE credential_id=0 GROUP BY lower(name), scope, owner_id
        )
    """
DROP_AGENT_RUNTIMES = "DROP TABLE agent_runtimes"

ALTER_AGENT_TASKS = "ALTER TABLE agent_tasks MODIFY skill_files MEDIUMTEXT"
ALTER_AGENT_TASKS__ALTER_SKILL_FILES_IF_NEEDED = "ALTER TABLE agent_tasks MODIFY skill_files MEDIUMTEXT"

ALTER_EVENTS__EVENTS_PAYLOAD_MEDIUMTEXT = (
    "ALTER TABLE events MODIFY COLUMN payload MEDIUMTEXT DEFAULT '{}'"
)

SELECT_ISSUE__TASKS_TO_ISSUE_RENAME_PRE_CR = "SELECT COUNT(*) FROM issue"
DROP_ISSUE = "DROP TABLE issue"

INSERT_IGNORE_META = "INSERT OR IGNORE INTO meta (key, value) VALUES ('m0_backup_done', '1')"
ALTERS_SESSION_EVENT_COLUMNS = (
    "ALTER TABLE devops_agent_session ADD COLUMN skill TEXT DEFAULT ''",
    "ALTER TABLE chat_agent_session ADD COLUMN skill TEXT DEFAULT ''",
    "ALTER TABLE devops_agent_session ADD COLUMN skill_id INTEGER DEFAULT 0",
    "ALTER TABLE chat_agent_session ADD COLUMN skill_id INTEGER DEFAULT 0",
    "ALTER TABLE chat_conversations ADD COLUMN session_id TEXT DEFAULT ''",
    "ALTER TABLE chat_conversations ADD COLUMN user_gitcode_token TEXT DEFAULT ''",
    "ALTER TABLE devops_agent_session ADD COLUMN repo_gitcode_token TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN actor TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN summary TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN backend TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN skill TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN exit_code INTEGER DEFAULT NULL",
    "ALTER TABLE events ADD COLUMN duration REAL DEFAULT NULL",
    "ALTER TABLE events ADD COLUMN agent_logs TEXT DEFAULT '[]'",
    "ALTER TABLE events ADD COLUMN started_at TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN completed_at TEXT DEFAULT ''",
    "ALTER TABLE devops_agent_session ADD COLUMN backend_session_id TEXT DEFAULT ''",
    "ALTER TABLE chat_conversations ADD COLUMN agent_session_id TEXT DEFAULT ''",
    "ALTER TABLE chat_conversations ADD COLUMN backend_session_id TEXT DEFAULT ''",
    "ALTER TABLE devops_agent_session ADD COLUMN backend_id INTEGER DEFAULT 0",
    "ALTER TABLE devops_agent_session ADD COLUMN token_status TEXT DEFAULT ''",
    "ALTER TABLE devops_agent_session ADD COLUMN repo_github_token TEXT DEFAULT ''",
    "ALTER TABLE agent_type ADD COLUMN default_backend_id INTEGER DEFAULT 0",
    "ALTER TABLE chat_agent_session ADD COLUMN backend_id INTEGER DEFAULT 0",
    "ALTER TABLE events ADD COLUMN result TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN scene_id TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN entity_type TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN cascade_reason TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN report_missing INTEGER DEFAULT 0",
    "ALTER TABLE events ADD COLUMN triggered_by TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN cascade_task_status TEXT DEFAULT ''",
    "ALTER TABLE events ADD COLUMN cascade_prev_event_status TEXT DEFAULT ''",
    "ALTER TABLE issue_state ADD COLUMN assignee TEXT DEFAULT ''",
    "ALTER TABLE skill DROP COLUMN current_version",
    "ALTER TABLE skill ADD COLUMN file_path VARCHAR(512) DEFAULT ''",
    "ALTER TABLE skill ADD COLUMN created_by VARCHAR(64) DEFAULT ''",
    "ALTER TABLE skill ADD COLUMN updated_by VARCHAR(64) DEFAULT ''",
)
ALTERS_ENGINE_CREDENTIAL_COLUMNS = (
    "ALTER TABLE runtime_credentials ADD COLUMN repo_key VARCHAR(512) DEFAULT NULL",
    "ALTER TABLE runtime_credentials ADD COLUMN tmp_percent DOUBLE DEFAULT 0",
    "ALTER TABLE runtime_credentials ADD COLUMN bandwidth_percent DOUBLE DEFAULT 0",
    "ALTER TABLE runtime_credentials ADD COLUMN bandwidth_mbps DOUBLE DEFAULT 0",
    "ALTER TABLE agent_runtimes ADD COLUMN repo_key VARCHAR(512) DEFAULT NULL",
)
ALTERS_SKILL_ENGINE_COLUMNS = (
    "ALTER TABLE agent_tasks ADD COLUMN project_info_file_urls TEXT DEFAULT ''",
    "ALTER TABLE agent_tasks ADD COLUMN knowledge_file_urls TEXT DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN worker_version TEXT DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN host_name VARCHAR(191) DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN probe_status VARCHAR(32) DEFAULT 'pending'",
    "ALTER TABLE agent_runtimes ADD COLUMN probe_latency INT DEFAULT 0",
    "ALTER TABLE agent_runtimes ADD COLUMN probe_last VARCHAR(64) DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN probe_error TEXT DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN probe_fail_count INT DEFAULT 0",
    "ALTER TABLE agent_runtimes ADD COLUMN scene_tags TEXT DEFAULT '[\"default\"]'",
    "ALTER TABLE agent_runtimes ADD COLUMN alias TEXT DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN tags_user_set INTEGER DEFAULT 0",
    "ALTER TABLE agent_runtimes ADD COLUMN health_reset_at VARCHAR(64) DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN role_tags TEXT DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN model_name TEXT DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN model_source TEXT DEFAULT ''",
    "ALTER TABLE agent_runtimes ADD COLUMN model_reported_at TEXT DEFAULT ''",
    "ALTER TABLE runtime_health_scores ADD COLUMN failed_tasks_effective INTEGER DEFAULT 0",
    "ALTER TABLE runtime_health_scores ADD COLUMN last_failure_at TEXT DEFAULT ''",
    "ALTER TABLE skill ADD COLUMN is_featured INTEGER DEFAULT 0",
    "ALTER TABLE skill ADD COLUMN like_count INTEGER DEFAULT 0",
    "ALTER TABLE skill ADD COLUMN sub_scene TEXT DEFAULT ''",
)
ALTERS_SCENE_CATEGORY_EVENT_SKIPPED = (
    "ALTER TABLE scene_category ADD COLUMN slug VARCHAR(64) DEFAULT ''",
    "ALTER TABLE event_skipped ADD COLUMN issue_id TEXT DEFAULT ''",
)
UPDATE_SCENE_CATEGORY = "UPDATE scene_category SET slug=? WHERE name=? AND (slug='' OR slug IS NULL)"
UPSERT_CHAT_AGENT_SESSION = "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, backend, skill, created_at, last_active_at) VALUES (?,?,?,?,?,datetime('now'),datetime('now'))"
SELECT_DEVOPS_AGENT_SESSION = "SELECT DISTINCT backend FROM devops_agent_session WHERE backend!='' AND backend IS NOT NULL"
UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES_3 = "UPDATE devops_agent_session SET backend_id=? WHERE backend=?"
UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES = "UPDATE devops_agent_session SET backend_id=? WHERE (backend='' OR backend IS NULL) AND backend_id=0"
SELECT_AGENT_TYPE = "SELECT DISTINCT default_backend FROM agent_type WHERE default_backend!='' AND default_backend IS NOT NULL"
UPDATE_AGENT_TYPE__MIGRATE_TABLES = "UPDATE agent_type SET default_backend_id=? WHERE default_backend=?"
UPDATE_AGENT_TYPE = "UPDATE agent_type SET default_backend_id=? WHERE (default_backend='' OR default_backend IS NULL) AND default_backend_id=0"
SELECT_CHAT_AGENT_SESSION = "SELECT DISTINCT backend FROM chat_agent_session WHERE backend!='' AND backend IS NOT NULL"
UPDATE_CHAT_AGENT_SESSION__MIGRATE_TABLES_2 = "UPDATE chat_agent_session SET backend_id=? WHERE backend=?"
UPDATE_CHAT_AGENT_SESSION__MIGRATE_TABLES = "UPDATE chat_agent_session SET backend_id=? WHERE (backend='' OR backend IS NULL) AND backend_id=0"
UPDATE_REPO_IM_GROUP_BINDING = "UPDATE repo_im_group_binding SET im_app_id=account WHERE (im_app_id IS NULL OR im_app_id='') AND account IS NOT NULL AND account!=''"
ALTER_REPO_IM_GROUP_BINDING = "ALTER TABLE repo_im_group_binding DROP COLUMN account"
ALTER_REPO_IM_GROUP_BINDING__MIGRATE_TABLES = "ALTER TABLE repo_im_group_binding RENAME COLUMN chat_id TO im_chat_id"
SELECT_META__MIGRATE_TABLES = "SELECT COUNT(*) FROM meta WHERE key=?"
UPSERT_META__MIGRATE_TABLES = "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)"
INSERT_IGNORE_DEVOPS_AGENT_SESSION = "INSERT OR IGNORE INTO devops_agent_session (id, repo_key, agent_type, backend, skill, oc_session_id, repo_gitcode_token, status, created_at, last_active_at) SELECT id, repo_key, agent_type, backend, skill, oc_session_id, repo_gitcode_token, status, created_at, last_active_at FROM agent_sessions"
SQL_DEVOPS_AGENT_SESSION = "Migrated agent_sessions data into devops_agent_session and dropped agent_sessions"
INSERT_IGNORE_AGENT_TYPE__MIGRATE_TABLES = "INSERT OR IGNORE INTO agent_type (agent_type, display_name, description, default_backend, icon, order_num, subscribe_events) VALUES (?,?,?,?,?,?,?)"
INSERT_IGNORE_SKILL = "INSERT OR IGNORE INTO skill (skill_name, display_name, description, agent_type, skill_path, scope, owner_id) VALUES (?,?,?,?,?,'official','')"
INSERT_IGNORE_SKILL__MIGRATE_TABLES = "INSERT OR IGNORE INTO skill (skill_name, display_name, description, agent_type, skill_path, scope, owner_id) VALUES (?,?,?,?,?,'user',?)"
UPDATE_DEVOPS_AGENT_SESSION__MIGRATE_TABLES_2 = "UPDATE devops_agent_session SET backend_session_id=oc_session_id WHERE backend_session_id='' AND oc_session_id!=''"
ALTER_VOD_CONVERSATIONS = "ALTER TABLE vod_conversations RENAME COLUMN feishu_chat_id TO im_chat_id"
ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES = "ALTER TABLE vod_conversations RENAME COLUMN feishu_chat_name TO im_channel_name"
ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES_2 = "ALTER TABLE vod_conversations RENAME COLUMN oc_session_id TO backend_session_id"
ALTER_VOD_CONVERSATIONS__MIGRATE_TABLES_3 = "ALTER TABLE vod_conversations ADD COLUMN im_provider TEXT DEFAULT 'feishu'"
UPDATE_CHAT_CONVERSATIONS = "UPDATE chat_conversations SET backend_session_id=session_id WHERE backend_session_id='' AND session_id!=''"
SELECT_SKILL__MIGRATE_TABLES = "SELECT id, skill_name FROM skill WHERE scope='official'"
DELETE_RUNTIME_CREDENTIALS = """
                    DELETE FROM runtime_credentials WHERE id NOT IN (
                        SELECT MIN(id) FROM runtime_credentials GROUP BY name
                    )
                """
UPDATE_ISSUE = (
    "UPDATE issue SET "
    "stage = COALESCE((SELECT s.stage FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), 'vod'), "
    "owner_agent = COALESCE((SELECT s.owner_agent FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), 'vod'), "
    "scene_id = COALESCE((SELECT s.scene_id FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), ''), "
    "scene_user_id = COALESCE((SELECT s.scene_user_id FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), 0), "
    "allow_scene_override = COALESCE((SELECT s.allow_scene_override FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), 0), "
    "a2a_seq = COALESCE((SELECT s.a2a_seq FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), a2a_seq), "
    "parent_issue_id = COALESCE((SELECT s.parent_issue_id FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), ''), "
    "is_subtask_mode = COALESCE((SELECT s.is_subtask_mode FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), is_subtask_mode), "
    "updated_at = COALESCE((SELECT s.updated_at FROM issue_state s "
    "                    WHERE s.repo_key=issue.repo_key "
    "                      AND s.issue_id='#'||issue.issue_number), '') "
    "WHERE EXISTS (SELECT 1 FROM issue_state s "
    "              WHERE s.repo_key=issue.repo_key AND s.issue_id='#'||issue.issue_number)"
)
SELECT_ISSUE_STATE = (
    "SELECT COUNT(*) FROM issue_state s WHERE NOT EXISTS ("
    "SELECT 1 FROM issue i WHERE i.repo_key=s.repo_key "
    "AND i.issue_number=CAST(REPLACE(s.issue_id,'#','') AS INTEGER))"
)
SELECT_ISSUE_STATE__MIGRATE_TABLES = (
    "SELECT COUNT(*) FROM issue_state s JOIN issue i "
    "ON i.repo_key=s.repo_key AND i.issue_number=CAST(REPLACE(s.issue_id,'#','') AS INTEGER) "
    "WHERE COALESCE(i.stage,'')<>COALESCE(s.stage,'')"
)
DROP_ISSUE_STATE = "DROP TABLE issue_state"

SELECT_META__BACKFILL_SCENE_DISPLAY_NAMES = "SELECT value FROM meta WHERE key='issue343_jwt_invalidated'"
UPSERT_META__BACKFILL_SCENE_DISPLAY_NAMES = "INSERT OR REPLACE INTO meta (key, value) VALUES ('issue343_jwt_invalidated', '1')"
SELECT_META__BACKFILL_SCENE_DISPLAY_NAMES_2 = "SELECT value FROM meta WHERE key='issue344_tokens_cleared'"
UPDATE_CHAT_CONVERSATIONS__BACKFILL_SCENE_DISPLAY_NAMES = "UPDATE chat_conversations SET user_gitcode_token = '' WHERE user_gitcode_token != ''"
UPDATE_AGENT_TASKS = "UPDATE agent_tasks SET user_gitcode_token = '' WHERE user_gitcode_token != ''"
UPSERT_META__BACKFILL_SCENE_DISPLAY_NAMES_2 = "INSERT OR REPLACE INTO meta (key, value) VALUES ('issue344_tokens_cleared', '1')"
SQL_CHAT_CONVERSATIONS = "Issue #344: cleared cached plaintext tokens from chat_conversations and agent_tasks"



def agent_runtimes_add_column(col: str) -> str:
    return f"ALTER TABLE agent_runtimes ADD COLUMN {col} TEXT DEFAULT ''"


def takeover_sessions_add_column(col: str, typ: str) -> str:
    return f"ALTER TABLE takeover_sessions ADD COLUMN {col} {typ}"


def events_pending_terminal_select(ph: str, batch: int) -> str:
    return (f"SELECT seq FROM events WHERE status IN ({ph}) "
            "AND (completed_at IS NULL OR completed_at='') "
            f"ORDER BY seq LIMIT {int(batch)}")


def events_backfill_completed_at_valued(seq_ph: str, status_ph: str, val_expr: str) -> str:
    return (f"UPDATE events SET completed_at={val_expr} "
            f"WHERE seq IN ({seq_ph}) AND status IN ({status_ph}) "
            "AND (completed_at IS NULL OR completed_at='')")


AGENT_RUNTIMES_HEALTH_ROWS = (
    "SELECT id, status, last_seen_at, health, credential_id, installed, healthy "
    "FROM agent_runtimes WHERE health IS NOT NULL AND health != ''")


def agent_runtimes_set_health(ph: str) -> str:
    return f"UPDATE agent_runtimes SET health={ph} WHERE id={ph} AND health={ph}"


def chat_agent_session_new_insert_select(cols: list[str]) -> str:
    _c = ",".join(cols)
    return f"INSERT INTO chat_agent_session_new ({_c}) SELECT {_c} FROM chat_agent_session"


def agent_runtimes_new_insert_select(cols: list[str]) -> str:
    _c = ",".join(cols)
    return f"INSERT INTO agent_runtimes_new ({_c}) SELECT {_c} FROM agent_runtimes"


UPDATE_ISSUE_ORG_CONTEXT_SNAPSHOT_ID_SENTINEL = (
    "UPDATE issue SET org_context_snapshot_id='' "
    "WHERE org_context_snapshot_id IN (0, '0')")
