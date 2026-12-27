from __future__ import annotations

import logging
import os
from contextlib import nullcontext
from typing import Any

log = logging.getLogger("devops-bot")

TABLE = "audit_logs"
MIGRATION_VERSION = "202612270001"
MIGRATION_NAME = "audit-logs-v2-schema"

D6_PAUSE_ENV = "GRAPE_AUDIT_LOGS_V2_MIGRATION_PAUSED"
D6_LOCK_WAIT_ENV = "GRAPE_DDL_LOCK_WAIT_TIMEOUT_SEC"
D6_LOCK_WAIT_DEFAULT_SEC = 10

V2_COLUMNS = {
    "ts_utc": "CHAR(24) DEFAULT ''",
    "trace_id": "CHAR(32) DEFAULT ''",
    "span_id": "CHAR(16) DEFAULT ''",
    "request_id": "VARCHAR(64) DEFAULT ''",
    "method": "VARCHAR(8) DEFAULT ''",
    "route": "VARCHAR(255) DEFAULT ''",
    "operation_id": "VARCHAR(128) DEFAULT ''",
    "status": "SMALLINT DEFAULT 0",
    "result": "VARCHAR(16) DEFAULT ''",
    "duration_ms": "INTEGER DEFAULT 0",
    "actor_type": "VARCHAR(16) DEFAULT ''",
    "actor_id": "TEXT DEFAULT ''",
    "subject_id": "TEXT DEFAULT ''",
    "target_type": "VARCHAR(32) DEFAULT ''",
    "target_id": "VARCHAR(512) DEFAULT ''",
    "repo_key": "VARCHAR(191) DEFAULT ''",
    "error_code": "VARCHAR(64) DEFAULT ''",
    "source": "VARCHAR(32) DEFAULT ''",
    "event_uid": "CHAR(32) DEFAULT ''",
    "user_agent": "VARCHAR(191) DEFAULT ''",
    "domain": "VARCHAR(16) DEFAULT ''",
    "op_type": "VARCHAR(16) DEFAULT ''",
    "hash_version": "SMALLINT DEFAULT 1",
}

ADMIN_VIEW = "audit_logs_admin_v"
ADMIN_VIEW_SQL = """
SELECT
    id, seq, event_uid, event_type, domain, actor_id, actor_type,
    operator_id, subject_id, op_type, target_type, target_id, repo_key,
    ip, method, route, operation_id, status, result, duration_ms,
    error_code, source, user_agent, trace_id, span_id, request_id,
    ts_utc, created_at, hash_version, detail, prev_hash, curr_hash
FROM audit_logs
"""

INDEX_COLUMNS = {
    "seq": ("seq",),
    "trace_id": ("trace_id",),
    "request_id": ("request_id",),
    "created_at": ("created_at",),
    "event_uid": ("event_uid",),
    "target_id": ("target_id",),
    "target": ("target_type", "target_id"),
    "domain": ("domain", "created_at"),
    "event_type": ("event_type",),
    "operation_id": ("operation_id",),
    "route": ("route",),
}


class MigrationPaused(RuntimeError):
    pass


def _migration_paused() -> bool:
    raw = (os.environ.get(D6_PAUSE_ENV) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _lock_wait_timeout_seconds() -> int:
    raw = (os.environ.get(D6_LOCK_WAIT_ENV) or "").strip()
    if not raw:
        return D6_LOCK_WAIT_DEFAULT_SEC
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return D6_LOCK_WAIT_DEFAULT_SEC
    return value if value > 0 else D6_LOCK_WAIT_DEFAULT_SEC


def _is_mysql(dialect: str | None = None) -> bool:
    if dialect:
        return dialect == "mysql"
    from src.api import db_setup as ds

    return ds._mysql_backend()


def _target_conn(conn: Any = None):
    if conn is not None:
        return conn, False
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("mgmt", default=_db), True


def _is_duplicate(exc: Exception) -> bool:
    code = getattr(exc, "args", (None,))[0]
    if code in (1050, 1060, 1061):
        return True
    text = str(exc).lower()
    return "duplicate column" in text or "already exists" in text or "duplicate key name" in text


def _apply_lock_wait_timeout(cur, is_mysql: bool) -> None:
    if not is_mysql:
        return
    try:
        cur.execute(f"SET SESSION lock_wait_timeout = {int(_lock_wait_timeout_seconds())}")
    except Exception as exc:
        log.warning(f"{MIGRATION_VERSION} SET SESSION lock_wait_timeout failed: {exc}")


def migrate_audit_logs_v2_schema(conn: Any = None, dialect: str | None = None) -> dict:
    from src.kernel import ddl_safety as dds
    from src.kernel.session_manager import db_lock

    if _migration_paused():
        raise MigrationPaused(
            f"{MIGRATION_VERSION} {MIGRATION_NAME} paused via {D6_PAUSE_ENV}=1（跳过 DDL，不盖章，不删列）")

    target, own = _target_conn(conn)
    is_mysql = _is_mysql(dialect)
    stats = {"engine": "mysql" if is_mysql else "sqlite",
             "added": [], "indexes_created": [], "view_created": False}
    with (db_lock if own else nullcontext()):
        cur = target.cursor()
        try:
            if is_mysql:
                cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {TABLE} (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    seq BIGINT NOT NULL UNIQUE,
                    event_type VARCHAR(64) NOT NULL,
                    user_id TEXT,
                    operator_id VARCHAR(512) NOT NULL DEFAULT '0',
                    ip VARCHAR(255) DEFAULT '',
                    detail TEXT,
                    prev_hash VARCHAR(64) DEFAULT '',
                    curr_hash VARCHAR(64) DEFAULT '',
                    created_at VARCHAR(32) DEFAULT '',
                    hash_version SMALLINT DEFAULT 1
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            else:
                cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {TABLE} (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    seq          INTEGER NOT NULL UNIQUE,
                    event_type   VARCHAR(64) NOT NULL,
                    user_id      TEXT DEFAULT 0,
                    operator_id  VARCHAR(512) NOT NULL DEFAULT '0',
                    ip           VARCHAR(255) DEFAULT '',
                    detail       TEXT DEFAULT '{{}}',
                    prev_hash    VARCHAR(64) DEFAULT '',
                    curr_hash    VARCHAR(64) DEFAULT '',
                    created_at   TEXT DEFAULT (datetime('now'))
                )""")
            before = set(dds.table_columns(cur, TABLE))
            _apply_lock_wait_timeout(cur, is_mysql)
            for name, ddl in V2_COLUMNS.items():
                if name in before:
                    continue
                dds.ensure_column(
                    cur, TABLE, name, ddl,
                    allow_copy=False,
                    strict=True,
                    raise_on_guard=True,
                    mysql_backend=lambda: is_mysql,
                )
            after = set(dds.table_columns(cur, TABLE))
            stats["added"] = [name for name in V2_COLUMNS
                              if name not in before and name in after]
            indexes = dds.index_names(cur, TABLE, mysql=is_mysql)
            created_at_col = "created_at(24)" if is_mysql else "created_at"
            for suffix, cols in INDEX_COLUMNS.items():
                name = f"idx_{TABLE}_{suffix}"
                if name in indexes:
                    continue
                resolved = tuple(created_at_col if c == "created_at" else c for c in cols)
                col_sql = ", ".join(resolved)
                if is_mysql:
                    stmt = (f"ALTER TABLE {TABLE} ADD INDEX {name} ({col_sql}), "
                            "ALGORITHM=INPLACE, LOCK=NONE")
                else:
                    stmt = f"CREATE INDEX IF NOT EXISTS {name} ON {TABLE} ({col_sql})"
                try:
                    cur.execute(stmt)
                    stats["indexes_created"].append(name)
                except Exception as exc:
                    if dds.is_existing_index_error(exc):
                        continue
                    if dds.is_mdl_timeout(exc):
                        raise dds.MdlWaitTimeout(str(exc)) from exc
                    raise
            if is_mysql:
                if not dds.view_exists(cur, ADMIN_VIEW, mysql=True):
                    try:
                        cur.execute(f"CREATE VIEW {ADMIN_VIEW} AS {ADMIN_VIEW_SQL}")
                        stats["view_created"] = True
                    except Exception as exc:
                        if not _is_duplicate(exc):
                            raise
            else:
                exists = dds.view_exists(cur, ADMIN_VIEW, mysql=False)
                cur.execute(f"CREATE VIEW IF NOT EXISTS {ADMIN_VIEW} AS {ADMIN_VIEW_SQL}")
                stats["view_created"] = not exists
            target.commit()
        finally:
            try:
                cur.close()
            except Exception:
                pass
    if stats["added"] or stats["indexes_created"] or stats["view_created"]:
        log.info(
            f"{MIGRATION_VERSION} {MIGRATION_NAME}: added={len(stats['added'])} "
            f"indexes={len(stats['indexes_created'])} view={stats['view_created']}")
    return stats


def verify_audit_logs_v2_schema(conn: Any = None, dialect: str | None = None) -> None:
    from src.kernel import ddl_safety as dds

    target, _own = _target_conn(conn)
    is_mysql = _is_mysql(dialect)
    try:
        cur = target.cursor()
        try:
            cols = set(dds.table_columns(cur, TABLE))
        finally:
            cur.close()
    except Exception as exc:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 不可读取: {exc}"
            "（不盖章，下次启动重试）") from exc
    missing_cols = [name for name in V2_COLUMNS if name not in cols]
    if missing_cols:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺列 {missing_cols}"
            "（不盖章，下次启动重试）")
    cur = target.cursor()
    try:
        indexes = dds.index_names(cur, TABLE, mysql=is_mysql)
    finally:
        cur.close()
    missing_idx = [f"idx_{TABLE}_{suffix}" for suffix in INDEX_COLUMNS
                   if f"idx_{TABLE}_{suffix}" not in indexes]
    if missing_idx:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺索引 {missing_idx}"
            "（不盖章，下次启动重试）")
    cur = target.cursor()
    try:
        if not dds.view_exists(cur, ADMIN_VIEW, mysql=is_mysql):
            raise RuntimeError(
                f"{MIGRATION_VERSION} post_check 未收敛：视图 {ADMIN_VIEW} 不存在"
                "（不盖章，下次启动重试）")
        cur.execute(f"SELECT 1 FROM {ADMIN_VIEW} LIMIT 1")
        cur.fetchone()
    finally:
        cur.close()
    log.info(f"{MIGRATION_VERSION} post_check 通过：{TABLE} 23 列 / 11 索引 / {ADMIN_VIEW} 视图在位")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": migrate_audit_logs_v2_schema,
    "domains": ("mgmt",),
    "post_check": verify_audit_logs_v2_schema,
}