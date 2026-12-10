from __future__ import annotations

_TABLE = "grape_t_plugin_install_requests"
_RUNTIME_TABLE = "agent_runtimes"
_COLUMN = ("desired_plugins", "TEXT DEFAULT '[]'")
# 入队/读取依赖的必需列：存量库若已有残缺同表（列缺失），post_check 必须拦下，
# 否则放行盖章后 INSERT/SELECT 失败被 `_enqueue_unified_queue` 吞成 comment 降级。
_QUEUE_REQUIRED_COLUMNS = (
    "plugin_name", "version", "source", "runtime_id", "repo_key",
    "agent_type", "status", "created_at", "updated_at",
)
# 存量库若已有残缺同表，除 post_check 拦截外必须能自愈补列，否则「永不盖章 +
# 每次启动 ERROR 重试」。补列 DDL 用常量默认值（SQLite ALTER ADD COLUMN 不接受
# 非常量默认），与 post_check/INSERT 依赖的列一一对应。
_QUEUE_COLUMN_DDL = {
    "plugin_name": "TEXT DEFAULT ''",
    "version": "TEXT DEFAULT ''",
    "source": "TEXT DEFAULT 'skill_ref'",
    "runtime_id": "INTEGER DEFAULT 0",
    "repo_key": "TEXT DEFAULT ''",
    "agent_type": "TEXT DEFAULT ''",
    "status": "TEXT DEFAULT 'queued'",
    "created_at": "TEXT DEFAULT ''",
    "updated_at": "TEXT DEFAULT ''",
}

VERSION = "202612040007"


def _ensure_queue_indexes(c) -> None:
    from src.kernel.config import log
    from src.kernel.mysql_compat import get_db_backend
    from src.domains.runtime.schema_ddl import _PLUGIN_INSTALL_REQUESTS_INDEXES

    mysql_backend = get_db_backend() == "mysql"
    for table, name, mysql_cols, sqlite_cols in _PLUGIN_INSTALL_REQUESTS_INDEXES:
        try:
            if mysql_backend:
                c.execute("SELECT COUNT(*) FROM information_schema.statistics "
                          "WHERE table_schema=DATABASE() AND table_name=? AND index_name=?",
                          (table, name))
                if int((c.fetchone() or [0])[0] or 0) == 0:
                    c.execute(f"CREATE INDEX {name} ON {table} {mysql_cols}")
            else:
                c.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} {sqlite_cols}")
        except Exception as e:  # noqa: BLE001 - 索引失败不阻断队列建表
            log.warning(f"{VERSION}: queue index {name} skipped: {e}")


def _ensure_desired_plugins_and_queue() -> None:
    from src.api import db_setup as ds
    from src.domains.runtime.schema_ddl import (
        _GRAPE_T_PLUGIN_INSTALL_REQUESTS_DDL as _PLUGIN_INSTALL_REQUESTS_DDL)
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_PLUGIN_INSTALL_REQUESTS_DDL)
        if ds._table_present(c, _TABLE):
            for col in _QUEUE_REQUIRED_COLUMNS:
                ds._ensure_column(c, _TABLE, col, _QUEUE_COLUMN_DDL[col],
                                  allow_copy=True, strict=True)
        _ensure_queue_indexes(c)
        if ds._table_present(c, _RUNTIME_TABLE):
            col, ddl = _COLUMN
            ds._ensure_column(c, _RUNTIME_TABLE, col, ddl, allow_copy=True, strict=True)
        db.commit()
    log.info(f"{VERSION}: ensured {_TABLE} + {_RUNTIME_TABLE}.{_COLUMN[0]}")


def _verify_desired_plugins_and_queue() -> None:
    from src.api import db_setup as ds
    from src.kernel.owner_db import db_pair

    from src.kernel.ddl_safety import table_columns

    db, _lock = db_pair("runtime")
    c = db.cursor()
    if not ds._table_present(c, _TABLE):
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    queue_cols = set(table_columns(c, _TABLE))
    missing = [col for col in _QUEUE_REQUIRED_COLUMNS if col not in queue_cols]
    if missing:
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{_TABLE} 缺列 {', '.join(missing)}"
            "（不盖章，下次启动重试）")
    if ds._table_present(c, _RUNTIME_TABLE):
        cols = set(table_columns(c, _RUNTIME_TABLE))
        if _COLUMN[0] not in cols:
            raise RuntimeError(
                f"{VERSION} post_check 未收敛：{_RUNTIME_TABLE} 缺列 {_COLUMN[0]}"
                "（不盖章，下次启动重试）")


MIGRATION = {
    "version": VERSION,
    "name": "issue5490-desired-plugins-and-install-queue",
    "kind": "safe",
    "fn": _ensure_desired_plugins_and_queue,
    "domains": ("runtime",),
    "post_check": _verify_desired_plugins_and_queue,
}