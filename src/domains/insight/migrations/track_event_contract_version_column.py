from __future__ import annotations

from src.domains.insight.track import ddl as _ddl
from src.kernel.config import log

TABLE = _ddl.TABLE_EVENT
COLUMN = "contract_version"
COLUMN_DDL = "VARCHAR(64) DEFAULT ''"


def _columns(conn) -> set:
    from src.kernel.mysql_compat import get_db_backend

    c = conn.cursor()
    if get_db_backend() == "mysql":
        c.execute(f"SHOW COLUMNS FROM `{TABLE}`")
        rows = c.fetchall()
        return {str(r[0]) for r in rows}
    c.execute(f"PRAGMA table_info({TABLE})")
    rows = c.fetchall()
    return {str(r[1]) for r in rows}


def add_track_event_contract_version_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        try:
            c.execute(f"SELECT 1 FROM {TABLE} LIMIT 0")
        except Exception:
            log.info(f"{TABLE} 不在本库，跳过 {COLUMN} 补列")
            return
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, allow_copy=True, strict=True)
        target.commit()
    log.info(f"202612280003 {TABLE}.{COLUMN} 补列完成")


def verify_track_event_contract_version_column(conn=None) -> None:
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    try:
        with db_lock:
            cols = _columns(target)
        missing = [COLUMN] if COLUMN not in cols else []
    except Exception as exc:
        raise RuntimeError(
            f"202612280003 post_check 未收敛：{TABLE} 读列失败 {exc}（不盖章，下次启动重试）"
        ) from exc
    if missing:
        raise RuntimeError(
            f"202612280003 post_check 未收敛：缺 {TABLE}.{COLUMN}（不盖章，下次启动重试）"
        )
    log.info(f"202612280003 post_check 通过：{TABLE}.{COLUMN} 在位")


MIGRATION = {
    "version": "202612280003",
    "name": "track-event-contract-version-column",
    "kind": "safe",
    "domains": ("insight",),
    "fn": add_track_event_contract_version_column,
    "post_check": verify_track_event_contract_version_column,
}