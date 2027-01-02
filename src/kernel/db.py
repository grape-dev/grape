from __future__ import annotations

import re

SCHEMA_MGMT = "grape_mgmt"
SCHEMA_RUNTIME = "grape_runtime"
SCHEMA_INSIGHT = "grape_insight"

SCHEMAS = (SCHEMA_MGMT, SCHEMA_RUNTIME, SCHEMA_INSIGHT)

SQLITE_PREFIX = {
    SCHEMA_MGMT: "mgmt_",
    SCHEMA_RUNTIME: "rt_",
    SCHEMA_INSIGHT: "ins_",
}

_MGMT_TABLES = (
    "grape_accounts", "external_identities", "verification_codes", "signup_whitelist",
    "login_whitelist", "login_failures", "exchange_codes", "binding_tickets",
    "audit_logs", "admin_accounts", "api_tokens", "session_api_tokens",
    "organization", "org_member", "org_invitation", "managed_repos", "user_repos",
    "grape_t_user_repo_favorites",
    "runtime_credentials", "devops_agent_session", "devops_pipeline_scene", "scene_market",
    "scene_category", "scene_likes", "scene_skill_ref", "scene_engine_detach_log", "skill",
    "skill_category", "skill_likes", "featured_templates", "vod_conversations", "community_posts",
    "community_comments", "community_post_likes", "user_feedback", "uploaded_files",
    "knowledge_write_queue", "feishu_onboard_task", "global_im_bot_config",
    "grape_im_instance", "bot_seen_messages", "repo_im_group_binding", "autopilot_tasks",
    "autopilot_executions", "autopilot_subscriptions", "oauth_states",
    "user_credentials", "outbound_content_ledger",
    "grape_t_credential_reveal_log", "grape_t_schema_migrations", "unified_user_mapping",
    "grape_t_security_keyring",
    "grape_t_scene_custom_env_jobs",
)
_RUNTIME_TABLES = (
    "events", "event_skipped", "event_active_guard", "grape_t_comment_dispatch_guard",
    "event_thread",
    "event_action_filter", "event_route_config", "agent_tasks", "task_messages", "issue",
    "issue_state", "issue_agent_session", "pipeline_instances", "agent_runtimes",
    "engine_capabilities", "agent_type_runtime_pool", "agent_shared_knowledge",
    "scene_knowledge_ref", "grape_t_engine_lifecycle_audit", "agent_type", "backend_agents",
    "distributed_locks", "meta",
    "chat_conversations", "chat_messages", "chat_agent_session",
    "grape_t_a2a_dispatch_fingerprint",
    "grape_t_skill_version", "grape_t_skill_file", "grape_t_skill_comment",
    "agent_type_config",
)
_INSIGHT_TABLES = (
    "obs_log", "obs_metric_rollup", "obs_runtime_samples", "obs_slo", "obs_slo_snapshots",
    "obs_alert_rules", "obs_alert_events", "obs_llm_usage", "obs_llm_usage_archive",
    "api_latency_log", "runtime_health_scores",
    "grape_t_obs_dashboard_layouts",
)

TABLE_REGISTRY: dict[str, str] = {}
for _t in _MGMT_TABLES:
    TABLE_REGISTRY[_t] = SCHEMA_MGMT
for _t in _RUNTIME_TABLES:
    TABLE_REGISTRY[_t] = SCHEMA_RUNTIME
for _t in _INSIGHT_TABLES:
    TABLE_REGISTRY[_t] = SCHEMA_INSIGHT

assert len(TABLE_REGISTRY) == len(_MGMT_TABLES) + len(_RUNTIME_TABLES) + len(_INSIGHT_TABLES)

_MIGRATION_LEDGER = "grape_t_schema_migrations"


def get_db_backend() -> str:
    try:
        from src.kernel.mysql_compat import get_db_backend as _g
        return _g()
    except Exception:
        return "sqlite"


def _unified_topology_hint() -> bool:
    import os
    topo = os.environ.get("GRAPE_DB_TOPOLOGY", "").strip().lower()
    if topo == "unified":
        return True
    if topo == "split":
        return False
    from src.kernel.mysql_compat import mysql_config
    return (mysql_config().get("database") or "").strip() in SCHEMAS


def schema_mode_enabled() -> bool:
    import os
    raw = os.environ.get("GRAPE_SCHEMA_MODE", "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    if get_db_backend() != "mysql":
        return False
    return _unified_topology_hint()


def table(schema: str, table_name: str) -> str:
    if not schema_mode_enabled():
        return table_name
    return _qualified_table(schema, table_name)


def _qualified_table(schema: str, table_name: str) -> str:
    if schema in SQLITE_PREFIX:
        if get_db_backend() == "mysql":
            return f"{schema}.{table_name}"
        return f"{SQLITE_PREFIX[schema]}{table_name}"
    return table_name


def t_mgmt(table_name: str) -> str:
    return table(SCHEMA_MGMT, table_name)


def t_runtime(table_name: str) -> str:
    return table(SCHEMA_RUNTIME, table_name)


def t_insight(table_name: str) -> str:
    return table(SCHEMA_INSIGHT, table_name)



_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")

_SQL_KEYWORDS = r"FROM|JOIN|INTO|UPDATE|TABLE|TO"
_TABLE_POS_RE = re.compile(
    r"(?i)\b(" + _SQL_KEYWORDS + r")(\s+)(IF\s+NOT\s+EXISTS\s+)?([`\"\[]?)(\w+)([`\"\]]?)"
)

_PRAGMA_TABLE_RE = re.compile(r"(?i)^(PRAGMA\s+table_info\s*\(\s*)(\w+)(\s*\)\s*)$")
_PRAGMA_INDEX_LIST_RE = re.compile(r"(?i)^(PRAGMA\s+index_list\s*\(\s*)(\w+)(\s*\)\s*)$")

_SQLITE_MASTER_NAMES_RE = re.compile(
    r"(?i)^(\s*SELECT\s+)name(\s+FROM\s+sqlite_master\b)(.*)$"
)
_SQLITE_MASTER_STRIP = (
    "CASE"
    " WHEN name LIKE 'mgmt_%' THEN substr(name, 6)"
    " WHEN name LIKE 'rt_%' THEN substr(name, 4)"
    " WHEN name LIKE 'ins_%' THEN substr(name, 5)"
    " ELSE name END AS name"
)

_CREATE_INDEX_ON_RE = re.compile(
    r"(?i)\b(CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"[`\"\[\]]?[\w]+[`\"\[\]]?\s+ON\s+)"
    r"([`\"\[\]]?)([\w]+)([`\"\[\]]?)"
)


def _qualify_segment(seg: str) -> str:
    def _sub(m: "re.Match[str]") -> str:
        kw, ws, ine, pre, name, post = m.groups()
        target = TABLE_REGISTRY.get(name)
        if not target:
            return m.group(0)
        mapped = table(target, name)
        return f"{kw}{ws}{ine or ''}{pre}{mapped}{post}"

    def _create_index_sub(m: "re.Match[str]") -> str:
        prefix, pre, name, post = m.groups()
        target = TABLE_REGISTRY.get(name)
        if not target:
            return m.group(0)
        return f"{prefix}{pre}{table(target, name)}{post}"

    def _pragma_sub(pattern: "re.Pattern[str]", sql: str) -> str:
        m = pattern.match(sql.strip())
        if not (m and m.group(2) in TABLE_REGISTRY):
            return sql
        return pattern.sub(
            lambda mm: mm.group(1) + table(TABLE_REGISTRY[mm.group(2)], mm.group(2)) + mm.group(3),
            sql.strip(),
        )

    seg = _pragma_sub(_PRAGMA_TABLE_RE, seg)
    seg = _pragma_sub(_PRAGMA_INDEX_LIST_RE, seg)
    if get_db_backend() == "sqlite":
        sm = _SQLITE_MASTER_NAMES_RE.match(seg.strip())
        if sm:
            return _SQLITE_MASTER_NAMES_RE.sub(
                lambda mm: mm.group(1) + _SQLITE_MASTER_STRIP + mm.group(2) + mm.group(3),
                seg.strip(),
            )
    seg = _CREATE_INDEX_ON_RE.sub(_create_index_sub, seg)
    return _TABLE_POS_RE.sub(_sub, seg)


def qualify_sql(sql: str) -> str:
    if not sql or not schema_mode_enabled():
        return sql
    out = []
    pos = 0
    for m in _LITERAL_RE.finditer(sql):
        out.append(_qualify_segment(sql[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_qualify_segment(sql[pos:]))
    return "".join(out)



def ensure_schemas(conn) -> None:
    if get_db_backend() != "mysql":
        return
    for schema in SCHEMAS:
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
    conn.commit()


def _ledger_rows(conn, backend: str) -> set:
    ledger = _qualified_table(SCHEMA_MGMT, _MIGRATION_LEDGER) if backend != "identity" else _MIGRATION_LEDGER
    try:
        rows = conn.execute(f"SELECT table_name FROM {ledger}").fetchall()
        return {r[0] for r in rows}
    except Exception:
        return set()


def migrate_sqlite_prefixes(conn, dry_run: bool = False) -> list:
    existing = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    done = _ledger_rows(conn, "sqlite")
    plan = []
    for name, schema in TABLE_REGISTRY.items():
        new = _qualified_table(schema, name)
        if name in existing and new not in existing and new != name and name not in done:
            plan.append((name, new))
    if dry_run:
        return plan
    ledger = _qualified_table(SCHEMA_MGMT, _MIGRATION_LEDGER)
    for old, new in plan:
        conn.execute(f"ALTER TABLE {old} RENAME TO {new}")
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {ledger} ("
        f"table_name TEXT PRIMARY KEY, target_schema TEXT, migrated_at TEXT "
        f"DEFAULT (datetime('now')))"
    )
    for old, new in plan:
        conn.execute(
            f"INSERT OR REPLACE INTO {ledger} (table_name, target_schema) VALUES (?, ?)",
            (old, TABLE_REGISTRY[old]),
        )
    conn.commit()
    return plan


def migrate_mysql_schemas(conn, dry_run: bool = False) -> list:
    ensure_schemas(conn)
    existing = set()
    for schema in SCHEMAS:
        for r in conn.execute(
            f"SELECT TABLE_NAME FROM information_schema.tables WHERE TABLE_SCHEMA='{schema}'"
        ).fetchall():
            existing.add(r[0])
    try:
        current = {r[0] for r in conn.execute("SHOW TABLES").fetchall()}
    except Exception:
        current = set()
    plan = []
    for name, schema in TABLE_REGISTRY.items():
        if name in current and name not in existing:
            plan.append((name, schema))
    if dry_run:
        return plan
    ledger = _qualified_table(SCHEMA_MGMT, _MIGRATION_LEDGER)
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {ledger} ("
        f"table_name VARCHAR(190) PRIMARY KEY, target_schema VARCHAR(64), "
        f"migrated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
    )
    for name, schema in plan:
        conn.execute(f"RENAME TABLE {name} TO {schema}.{name}")
        conn.execute(f"REPLACE INTO {ledger} (table_name, target_schema) VALUES (%s, %s)",
            (name, schema),
        )
    conn.commit()
    return plan



class SchemaSQLiteCursor:

    def __init__(self, cur):
        object.__setattr__(self, "_cur", cur)

    def execute(self, sql, params=()):
        return SchemaSQLiteCursor(self.__dict__["_cur"].execute(
            qualify_sql(sql), params))

    def executemany(self, sql, seq_of_params):
        return SchemaSQLiteCursor(self.__dict__["_cur"].executemany(
            qualify_sql(sql), seq_of_params))

    def __getattr__(self, name):
        return getattr(self.__dict__["_cur"], name)

    def __setattr__(self, name, value):
        setattr(self.__dict__["_cur"], name, value)

    def __iter__(self):
        return iter(self.__dict__["_cur"])


class SchemaSQLiteDB:

    def __init__(self, conn):
        object.__setattr__(self, "_conn", conn)

    def cursor(self, *args, **kwargs):
        return SchemaSQLiteCursor(self.__dict__["_conn"].cursor(*args, **kwargs))

    def execute(self, sql, params=()):
        return SchemaSQLiteCursor(self.__dict__["_conn"].execute(
            qualify_sql(sql), params))

    def executemany(self, sql, seq_of_params):
        return SchemaSQLiteCursor(self.__dict__["_conn"].executemany(
            qualify_sql(sql), seq_of_params))

    def executescript(self, sql):
        conn = self.__dict__["_conn"]
        conn.commit()
        cur = None
        for stmt in _split_script(sql):
            cur = conn.execute(qualify_sql(stmt))
        return cur

    def commit(self):
        self.__dict__["_conn"].commit()

    def rollback(self):
        self.__dict__["_conn"].rollback()

    def close(self):
        self.__dict__["_conn"].close()

    def __getattr__(self, name):
        return getattr(self.__dict__["_conn"], name)

    def __setattr__(self, name, value):
        setattr(self.__dict__["_conn"], name, value)


def _split_script(sql: str) -> list:
    stmts, buf, in_lit = [], [], False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            in_lit = not in_lit
            buf.append(ch)
        elif ch == ";" and not in_lit:
            stmts.append("".join(buf) + ";")
            buf = []
        else:
            buf.append(ch)
        i += 1
    if "".join(buf).strip():
        stmts.append("".join(buf))
    return stmts
