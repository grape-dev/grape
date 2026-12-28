from __future__ import annotations

from typing import Any

TABLE = "user_feedback"

COLUMNS = (
    ("app_id", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("origin", "VARCHAR(32) NOT NULL DEFAULT ''"),
)
INDEXES = (
    ("idx_user_feedback_voice_origin_created",
     "CREATE INDEX IF NOT EXISTS idx_user_feedback_voice_origin_created "
     "ON user_feedback(origin, created_at)"),
)


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def _index_present(c, name: str) -> bool:
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "mysql":
        c.execute(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name=%s AND index_name=%s",
            (TABLE, name))
        row = c.fetchone()
        return bool(row and int(row[0] or 0) > 0)
    c.execute("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (name,))
    return c.fetchone() is not None


def add_feedback_voice_columns(conn: Any = None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"声音来源两列由 mgmt 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, allow_copy=True,
                              strict=True, raise_on_guard=True)
        for name, ddl in INDEXES:
            if not _index_present(c, name):
                c.execute(ddl)
        target.commit()


def verify_feedback_voice_columns(conn: Any = None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    cur = target.cursor()
    cols = set(_columns_of(cur, TABLE))
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    missing.extend(name for name, _ddl in INDEXES if not _index_present(cur, name))
    if missing:
        raise RuntimeError(
            f"202612280001 post_check 未收敛：{TABLE} 缺列/索引 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612280001 post_check 通过：{TABLE} 声音来源两列与清理索引在位")


MIGRATION = {
    "version": "202612280001",
    "name": "voice-unified-feedback-columns",
    "kind": "safe",
    "fn": add_feedback_voice_columns,
    "domains": ("mgmt",),
    "post_check": verify_feedback_voice_columns,
}