
SELECT_ORGANIZATION = "SELECT id FROM organization WHERE owner_id=? AND is_personal=1"
INSERT_ORGANIZATION = "INSERT INTO organization (name, slug, owner_id, is_personal) VALUES (?, ?, ?, 1)"
INSERT_IGNORE_ORG_MEMBER = "INSERT OR IGNORE INTO org_member (org_id, user_id, role) VALUES (?, ?, 'owner')"

SELECT_MANAGED_REPOS = "SELECT repo_key FROM managed_repos WHERE org_id='' OR org_id IS NULL"
SELECT_USER_REPOS__MIGRATE_DATA_TO_PERSONAL_ORG = "SELECT user_id FROM user_repos WHERE repo_key=? AND is_admin=1 LIMIT 1"
SELECT_ORGANIZATION__MIGRATE_DATA_TO_PERSONAL_ORG_2 = "SELECT id FROM organization WHERE owner_id=? AND is_personal=1"
UPDATE_MANAGED_REPOS__MIGRATE_DATA_TO_PERSONAL_ORG = "UPDATE managed_repos SET org_id=? WHERE repo_key=?"
SELECT_ORGANIZATION__MIGRATE_DATA_TO_PERSONAL_ORG_3 = "SELECT id FROM organization WHERE owner_id=? AND is_personal=1"
SELECT_ORGANIZATION__MIGRATE_DATA_TO_PERSONAL_ORG = "SELECT id FROM organization WHERE owner_id=? AND is_personal=1"
SELECT_MANAGED_REPOS__MIGRATE_DATA_TO_PERSONAL_ORG = "SELECT org_id FROM managed_repos WHERE repo_key=?"

ALTER_GRAPE_ACCOUNTS = "ALTER TABLE grape_accounts MODIFY COLUMN email VARCHAR(255) DEFAULT NULL"

ALTER_GRAPE_T_CHANNEL_OUTBOUND_CARD__PAYLOAD_MEDIUMTEXT = (
    "ALTER TABLE grape_t_channel_outbound_card "
    "MODIFY COLUMN payload MEDIUMTEXT NOT NULL DEFAULT '{}'"
)

INSERT_IGNORE_EVENT_ACTION_FILTER = (
    "INSERT OR IGNORE INTO event_action_filter "
    "(event_type, action, allow, actor, require_changes, block_changes, handle_side_effect, priority, enabled, created_at, updated_at) "
    "VALUES (?,?,?,?,?,?,?,0,1,datetime('now'),datetime('now'))"
)

SELECT_EVENT_ACTION_FILTER_KEYS__FN_SEED_EVENT_ACTION_FILTER_ONCE = "SELECT event_type, action FROM event_action_filter"

INSERT_IGNORE_EVENT_ROUTE_CONFIG = "INSERT OR IGNORE INTO event_route_config (repo_key, event_type, skill) VALUES (?,?,?)"
INSERT_IGNORE_EVENT_ROUTE_CONFIG__INSERT_SEED_DATA = "INSERT OR IGNORE INTO event_route_config (repo_key, event_type, skill) VALUES (?,?,?)"

SELECT_LOGIN_WHITELIST = "SELECT COUNT(*) FROM login_whitelist"
INSERT_IGNORE_LOGIN_WHITELIST = "INSERT OR IGNORE INTO login_whitelist (provider, username, remark) VALUES (?, ?, ?)"

ALTER_LOGIN_WHITELIST = (
    "ALTER TABLE login_whitelist ADD COLUMN username_lower VARCHAR(128) "
    "AS (LOWER(NULLIF(username, ''))) STORED"
)
ALTER_LOGIN_WHITELIST__FN_LOGIN_WHITELIST_ROW_COLUM = (
    "ALTER TABLE login_whitelist ADD UNIQUE INDEX uq_login_whitelist_row "
    "(provider, username_lower)"
)

INSERT_IGNORE_SKILL_CATEGORY = "INSERT OR IGNORE INTO skill_category (name, slug, icon, order_num, is_active) VALUES (?,?,?,?,1)"


SELECT_SCENE_MARKET__INIT_SCENE_MARKET_DATA_2 = "SELECT COUNT(*) FROM scene_market WHERE source='official'"
SELECT_SCENE_MARKET__INIT_SCENE_MARKET_DATA = "SELECT DISTINCT name, display_name, description, nodes_json, onboarding FROM scene_market WHERE source='official' AND is_active=1"
SELECT_DEVOPS_PIPELINE_SCENE__INIT_SCENE_MARKET_DATA = "SELECT scene_id, name, description, nodes_json, onboarding FROM devops_pipeline_scene WHERE scope='official'"
INSERT_IGNORE_SCENE_MARKET = (
    "INSERT OR IGNORE INTO scene_market "
    "(name, display_name, version, description, market_description, icon, category_id, "
    "is_featured, like_count, source, source_user_id, recommended_template, nodes_json, onboarding, is_active) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)"
)

SELECT_SCENE_SKILL_REF = "SELECT id, skill_name FROM scene_skill_ref WHERE skill_id=0"
UPDATE_SCENE_SKILL_REF = "UPDATE scene_skill_ref SET skill_id=? WHERE id=?"
SELECT_SCENE_MARKET = "SELECT id, nodes_json FROM scene_market WHERE is_active=1"
INSERT_IGNORE_SCENE_SKILL_REF = "INSERT OR IGNORE INTO scene_skill_ref (scene_id, skill_id, skill_name) VALUES (?,?,?)"

SELECT_ADMIN_ACCOUNTS = "SELECT COUNT(*) FROM admin_accounts"
INSERT_ADMIN_ACCOUNTS = "INSERT INTO admin_accounts (username, password_hash, is_super, token_version) VALUES (?,?,1,0)"

ALTER_GRAPE_T_PATROL_FINDINGS = "ALTER TABLE grape_t_patrol_findings RENAME TO grape_t_patrol_findings_old"
INSERT_GRAPE_T_PATROL_FINDINGS = "INSERT INTO grape_t_patrol_findings SELECT * FROM grape_t_patrol_findings_old"

SELECT_DEVOPS_PIPELINE_SCENE = (
    "SELECT id, repo_key, nodes_json, created_by "
    "FROM devops_pipeline_scene WHERE is_active=1"
)
SELECT_SCENE_MARKET__FN_SCENE_NODES_SKILL_ID_BACK = "SELECT id, repo_key, source_user_id, nodes_json FROM scene_market"
SELECT_UNIFIED_USER_MAPPING = (
    "SELECT user_id FROM unified_user_mapping "
    "WHERE gitcode_user=? AND user_id IS NOT NULL AND user_id NOT IN ('', '0') LIMIT 1"
)
UPDATE_DEVOPS_PIPELINE_SCENE = "UPDATE devops_pipeline_scene SET nodes_json=? WHERE id=?"
UPDATE_SCENE_MARKET = "UPDATE scene_market SET nodes_json=? WHERE id=?"

SELECT_GRAPE_T_SCHEMA_MIGRATIONS = "SELECT version, name, checksum FROM grape_t_schema_migrations"
UPSERT_GRAPE_T_SCHEMA_MIGRATIONS = (
    "INSERT OR REPLACE INTO grape_t_schema_migrations "
    "(version, name, kind, applied_at, duration_ms, checksum) "
    "VALUES (?,?,?,?,?,?)"
)
UPSERT_GRAPE_T_SCHEMA_MIGRATIONS__RUN_MIGRATIONS_WITH_CONN = (
    "INSERT OR REPLACE INTO grape_t_schema_migrations "
    "(version, name, kind, applied_at, duration_ms, checksum) "
    "VALUES (?,?,?,?,?,?)"
)

SELECT_GRAPE_ACCOUNTS = "SELECT COUNT(*) FROM grape_accounts"

UPDATE_AGENT_SHARED_KNOWLEDGE = (
    "UPDATE agent_shared_knowledge SET source = 'system' "
    "WHERE scope = 'baseline' AND (source IS NULL OR source = '')"
)
UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND = (
    "UPDATE agent_shared_knowledge SET source = 'agent' "
    "WHERE scope IN ('project', 'issue', 'issue_agent') AND (source IS NULL OR source = '')"
)
UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND_2 = (
    "UPDATE agent_shared_knowledge SET source = 'manual' "
    "WHERE scope = 'member' AND (source IS NULL OR source = '')"
)
SELECT_AGENT_SHARED_KNOWLEDGE = (
    "SELECT id, scope, source, agent_type, issue_num, name, file_path, obs_key, description "
    "FROM agent_shared_knowledge "
    "WHERE name IS NULL OR name = '' OR name = ? "
    "OR description = ? OR description IS NULL OR description = ''"
)
UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND_3 = "UPDATE agent_shared_knowledge SET name=?, description=? WHERE id=?"
DELETE_SCENE_KNOWLEDGE_REF = (
    "DELETE FROM scene_knowledge_ref WHERE knowledge_id IN ("
    "SELECT id FROM agent_shared_knowledge WHERE scope='baseline' "
    "AND id NOT IN (SELECT keep.keep_id FROM ("
    "SELECT MAX(id) AS keep_id FROM agent_shared_knowledge "
    "WHERE scope='baseline' GROUP BY repo_key, scope, name) AS keep))"
)
DELETE_AGENT_SHARED_KNOWLEDGE = (
    "DELETE FROM agent_shared_knowledge WHERE scope='baseline' "
    "AND id NOT IN (SELECT keep.keep_id FROM ("
    "SELECT MAX(id) AS keep_id FROM agent_shared_knowledge "
    "WHERE scope='baseline' GROUP BY repo_key, scope, name) AS keep)"
)
DELETE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND = (
    "DELETE FROM scene_knowledge_ref WHERE knowledge_id IN ("
    "SELECT id FROM agent_shared_knowledge WHERE scope != 'baseline' "
    "AND id NOT IN (SELECT keep.keep_id FROM ("
    "SELECT MAX(id) AS keep_id FROM agent_shared_knowledge "
    "WHERE scope != 'baseline' GROUP BY repo_key, scope, agent_type, issue_num, file_path) AS keep))"
)
DELETE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND = (
    "DELETE FROM agent_shared_knowledge WHERE scope != 'baseline' "
    "AND id NOT IN (SELECT keep.keep_id FROM ("
    "SELECT MAX(id) AS keep_id FROM agent_shared_knowledge "
    "WHERE scope != 'baseline' GROUP BY repo_key, scope, agent_type, issue_num, file_path) AS keep)"
)
INSERT_IGNORE_SCENE_KNOWLEDGE_REF = (
    "INSERT OR IGNORE INTO scene_knowledge_ref (knowledge_id, scene_id, agent_type, issue_num, enabled, created_by) "
    "SELECT id, '', '', 0, 1, 'system' FROM agent_shared_knowledge "
    "WHERE scope = 'baseline' AND source = 'system'"
)
INSERT_IGNORE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND = (
    "INSERT OR IGNORE INTO scene_knowledge_ref (knowledge_id, scene_id, agent_type, issue_num, enabled, created_by) "
    "SELECT id, '', agent_type, 0, 1, 'system' FROM agent_shared_knowledge "
    "WHERE scope = 'project' AND source = 'agent'"
)
INSERT_IGNORE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND_2 = (
    "INSERT OR IGNORE INTO scene_knowledge_ref (knowledge_id, scene_id, agent_type, issue_num, enabled, created_by) "
    "SELECT id, '', '', issue_num, 1, 'system' FROM agent_shared_knowledge "
    "WHERE scope = 'issue' AND source = 'agent'"
)
INSERT_IGNORE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND_3 = (
    "INSERT OR IGNORE INTO scene_knowledge_ref (knowledge_id, scene_id, agent_type, issue_num, enabled, created_by) "
    "SELECT id, '', agent_type, issue_num, 1, 'system' FROM agent_shared_knowledge "
    "WHERE scope = 'issue_agent' AND source = 'agent' AND agent_type != ''"
)
DELETE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND_2 = (
    "DELETE FROM scene_knowledge_ref WHERE knowledge_id IN "
    "(SELECT id FROM agent_shared_knowledge WHERE scope = 'member') "
    "AND created_by = 'system'"
)
UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND_4 = (
    "UPDATE agent_shared_knowledge SET status='accepted' "
    "WHERE status='rejected' AND obs_key != '' AND content_hash != '' "
    "AND obs_key IS NOT NULL AND content_hash IS NOT NULL"
)
SELECT_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND = (
    "SELECT id, obs_key FROM agent_shared_knowledge "
    "WHERE obs_key != '' AND (content_hash = '' OR content_hash IS NULL)"
)
UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_DEDUP_AND_5 = "UPDATE agent_shared_knowledge SET content_hash=? WHERE id=?"
SELECT_SCENE_KNOWLEDGE_REF = (
    "SELECT EXISTS(SELECT 1 FROM scene_knowledge_ref "
    "WHERE knowledge_id NOT IN (SELECT id FROM agent_shared_knowledge))"
)
DELETE_SCENE_KNOWLEDGE_REF__MIGRATE_KNOWLEDGE_DEDUP_AND_3 = (
    "DELETE FROM scene_knowledge_ref "
    "WHERE knowledge_id NOT IN (SELECT id FROM agent_shared_knowledge)"
)

UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE = "UPDATE agent_shared_knowledge SET archived=0 WHERE archived=1"
SELECT_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE = (
    "SELECT id, repo_key, scope, agent_type, issue_num, obs_key, file_path "
    "FROM agent_shared_knowledge WHERE obs_key != '' AND obs_key IS NOT NULL"
)
UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_2 = "UPDATE agent_shared_knowledge SET obs_key=? WHERE id=?"
SELECT_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_2 = (
    "SELECT id, repo_key, file_path FROM agent_shared_knowledge "
    "WHERE file_path != '' AND file_path IS NOT NULL"
)
UPDATE_AGENT_SHARED_KNOWLEDGE__MIGRATE_KNOWLEDGE_3 = "UPDATE agent_shared_knowledge SET file_path=? WHERE id=?"

ALTERS_USER_AND_KNOWLEDGE_COLUMNS = (
    "ALTER TABLE agent_shared_knowledge ADD COLUMN obs_key VARCHAR(512) DEFAULT ''",
    "ALTER TABLE agent_shared_knowledge ADD COLUMN content_hash VARCHAR(64) DEFAULT ''",
    "ALTER TABLE agent_shared_knowledge ADD COLUMN updated_at TEXT DEFAULT ''",
    "ALTER TABLE agent_shared_knowledge ADD COLUMN source TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE agent_shared_knowledge ADD COLUMN archived INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE agent_shared_knowledge ADD COLUMN description TEXT DEFAULT ''",
    "ALTER TABLE agent_shared_knowledge ADD COLUMN name VARCHAR(256) DEFAULT ''",
)
ALTERS_SCENE_COLUMNS = (
    "ALTER TABLE devops_pipeline_scene ADD COLUMN market_scene_id INTEGER DEFAULT NULL",
    "ALTER TABLE scene_skill_ref ADD COLUMN skill_id INTEGER DEFAULT 0",
    "ALTER TABLE scene_market ADD COLUMN tags VARCHAR(256) DEFAULT ''",
    "ALTER TABLE scene_market ADD COLUMN author VARCHAR(64) DEFAULT ''",
    "ALTER TABLE scene_market ADD COLUMN content_hash VARCHAR(64) DEFAULT ''",
    "ALTER TABLE scene_market ADD COLUMN obs_icon_key VARCHAR(256) DEFAULT ''",
)
ALTERS_USER_FEEDBACK_COLUMNS = (
    "ALTER TABLE user_feedback ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_feedback ADD COLUMN event_seq INTEGER DEFAULT NULL",
    "ALTER TABLE user_feedback ADD COLUMN task_id VARCHAR(191) DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN issue_id INTEGER DEFAULT NULL",
    "ALTER TABLE user_feedback ADD COLUMN issue_number VARCHAR(32) DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN agent_type VARCHAR(32) DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN engine_info TEXT DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN fail_summary TEXT DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN source VARCHAR(16) DEFAULT 'user'",
    "ALTER TABLE user_feedback ADD COLUMN skill_id INTEGER DEFAULT NULL",
    "ALTER TABLE user_feedback ADD COLUMN skill_name VARCHAR(191) DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN skill_scope VARCHAR(16) DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN issue_url TEXT DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN issue_number VARCHAR(32) DEFAULT ''",
    "ALTER TABLE user_feedback ADD COLUMN converted_at VARCHAR(64) DEFAULT NULL",
    "ALTER TABLE user_feedback ADD COLUMN feedback_kind VARCHAR(32) DEFAULT ''",
)
UPDATE_MANAGED_REPOS = (
    "UPDATE managed_repos SET bot_username=? "
    "WHERE (bot_username='devops-bot' OR bot_username='' OR bot_username IS NULL) "
    "AND repo_key NOT LIKE 'github:%'"
)
UPDATE_MANAGED_REPOS__MIGRATE_TABLES = (
    "UPDATE managed_repos SET bot_username=? "
    "WHERE (bot_username='devops-bot' OR bot_username='' OR bot_username IS NULL) "
    "AND repo_key LIKE 'github:%'"
)
UPDATE_MANAGED_REPOS__MIGRATE_TABLES_2 = (
    "UPDATE managed_repos SET bot_username=? "
    "WHERE bot_username=? AND repo_key LIKE 'github:%'"
)
UPDATE_DEVOPS_PIPELINE_SCENE__MIGRATE_TABLES = "UPDATE devops_pipeline_scene SET pr_subscription_enabled=1, scene_type='standard' WHERE scene_type='pr_subscription'"

ALTER_SCENE_MARKET__REBUILD_SCENE_MARKET_UNIQUE = (
    "ALTER TABLE scene_market ADD UNIQUE INDEX uk_name_scope_user_repo "
    "(name, scope, source_user_id, repo_key)"
)
ALTER_SCENE_MARKET = "ALTER TABLE scene_market RENAME TO scene_market_old"
INSERT_SCENE_MARKET = (
    "INSERT INTO scene_market SELECT "
    "id, name, display_name, version, description, market_description, "
    "icon, category_id, is_featured, like_count, source, source_user_id, "
    "recommended_template, nodes_json, onboarding, tags, author, "
    "content_hash, obs_icon_key, is_active, "
    "COALESCE(scope, 'official'), COALESCE(repo_key, ''), "
    "created_by, updated_by, created_at, updated_at "
    "FROM scene_market_old"
)

SELECT_DEVOPS_PIPELINE_SCENE__MIGRATE_SCENE_TABLE_TO_REPO = (
    "SELECT scene_id, name, description, scope, repo_key, user_id, nodes_json, onboarding, is_active "
    "FROM devops_pipeline_scene"
)
SELECT_USER_REPOS = "SELECT user_id, repo_key FROM user_repos"
DROP_DEVOPS_PIPELINE_SCENE = "DROP TABLE devops_pipeline_scene"

INSERT_IGNORE_SCENE_MARKET__SEED_OFFICIAL_SCENE_MARKET_F = (
    "INSERT OR IGNORE INTO scene_market "
    "(name, display_name, version, description, market_description, category_id, is_featured, like_count, source, source_user_id, recommended_template, nodes_json, onboarding, is_active) "
    "VALUES (?,?, '1.0.0', '', ?, 1, 0, 0, 'official', 0, '', ?, ?, 1)"
)

ALTER_DEVOPS_PIPELINE_SCENE = "ALTER TABLE devops_pipeline_scene ADD COLUMN display_name TEXT DEFAULT ''"
SELECT_SCENE_MARKET__BACKFILL_SCENE_DISPLAY_NAMES = (
    "SELECT DISTINCT name, display_name FROM scene_market "
    "WHERE source='official' AND is_active=1 AND display_name<>''"
)
SELECT_DEVOPS_PIPELINE_SCENE__BACKFILL_SCENE_DISPLAY_NAMES = "SELECT id, scene_id, name, display_name FROM devops_pipeline_scene"
UPDATE_DEVOPS_PIPELINE_SCENE__BACKFILL_SCENE_DISPLAY_NAMES = "UPDATE devops_pipeline_scene SET display_name=? WHERE id=?"
UPDATE_GRAPE_ACCOUNTS = "UPDATE grape_accounts SET token_version = token_version + 1"

SQL_USER_CREDENTIALS__UC_UNIQUE_KEY_COLUMNS = "SHOW INDEX FROM user_credentials"

INSERT_USER_CREDENTIALS = (
    "INSERT INTO user_credentials__uqkind "
    "(id, user_id, provider, kind, config_json, created_at, updated_at) "
    "SELECT COALESCE(id,''), user_id, provider, COALESCE(kind,''), "
    "config_json, COALESCE(created_at,''), COALESCE(updated_at,'') "
    "FROM user_credentials"
)

SQL_USER_CREDENTIALS = (
    "RENAME TABLE user_credentials TO user_credentials__old_backup, "
    "user_credentials__uqkind TO user_credentials"
)





def login_whitelist_clear_null_literal(col: str) -> str:
    return (f"UPDATE login_whitelist SET {col}='' "
            f"WHERE {col} IS NOT NULL AND UPPER(TRIM({col}))='NULL'")


def managed_repos_add_column(col: str) -> str:
    return f"ALTER TABLE managed_repos ADD COLUMN {col} TEXT DEFAULT ''"


def managed_repos_select_column(col: str) -> str:
    return (f"SELECT repo_key, {col} FROM managed_repos "
            f"WHERE {col} IS NOT NULL AND {col} != ''")


def unified_user_mapping_widen_dingtalk(suffix: str) -> str:
    return f"ALTER TABLE unified_user_mapping MODIFY dingtalk_user_id VARCHAR(191){suffix}"


def scene_market_drop_index(index_name: str) -> str:
    return f"ALTER TABLE scene_market DROP INDEX `{index_name}`"
