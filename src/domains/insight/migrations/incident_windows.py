from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)


def _table_exists(cursor: Any, name: str) -> bool:
    from src.kernel.session_manager import _is_mysql_backend

    if _is_mysql_backend():
        cursor.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (name,))
    else:
        cursor.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (name,))
    row = cursor.fetchone()
    return bool(row and int(row[0] or 0))


def ensure_incident_tables() -> None:
    from src.domains.insight.schema_ddl import (
        _OBS_INCIDENT_ISSUES_DDL,
        _OBS_INCIDENT_WINDOWS_DDL,
    )
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute(_OBS_INCIDENT_WINDOWS_DDL)
        c.execute(_OBS_INCIDENT_ISSUES_DDL)
        db.commit()
    log.info("202612170009 事故观测表就绪：grape_t_obs_incident_windows / "
             "grape_t_obs_incident_issues")


def verify_incident_tables() -> None:
    from src.kernel.session_manager import db, db_lock

    missing = []
    with db_lock:
        c = db.cursor()
        for name in ("grape_t_obs_incident_windows", "grape_t_obs_incident_issues"):
            if not _table_exists(c, name):
                missing.append(name)
    if missing:
        raise RuntimeError(
            f"202612170009 post_check 未收敛：缺表 {', '.join(missing)}（不盖章，下次启动重试）"
        )
    log.info("202612170009 post_check 通过：事故观测两张表在位")
