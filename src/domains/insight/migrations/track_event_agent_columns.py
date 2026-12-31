from __future__ import annotations

from typing import Any

from src.domains.insight.track import ddl as _ddl
from src.kernel.config import log

TABLE = _ddl.TABLE_EVENT
COLUMNS = (
    ("agent_type", "VARCHAR(32) DEFAULT ''"),
    ("agent_node", "VARCHAR(64) DEFAULT ''"),
)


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


def add_track_event_agent_columns(conn: Any = None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        if not ds._table_present(c, TABLE):
            log.info(f"{TABLE} 不在本库，跳过 agent 列补列")
            return
        for col, col_ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, col_ddl, allow_copy=True, strict=True)
        target.commit()
    log.info(f"202612300004 {TABLE} agent 两列补列完成")


def verify_track_event_agent_columns(conn: Any = None) -> None:
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    try:
        with db_lock:
            cols = _columns(target)
        missing = [col for col, _ddl in COLUMNS if col not in cols]
    except Exception as exc:
        raise RuntimeError(
            f"202612300004 post_check 未收敛：{TABLE} 读列失败 {exc}（不盖章，下次启动重试）"
        ) from exc
    if missing:
        raise RuntimeError(
            f"202612300004 post_check 未收敛：缺 {TABLE} 列 {missing}（不盖章，下次启动重试）"
        )
    log.info(f"202612300004 post_check 通过：{TABLE} agent 两列在位")


MIGRATION = {
    "version": "202612300004",
    "name": "track-event-agent-columns",
    "kind": "safe",
    "domains": ("insight",),
    "fn": add_track_event_agent_columns,
    "post_check": verify_track_event_agent_columns,
}