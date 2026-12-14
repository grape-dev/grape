"""建事故观测两张表（迁移 202612150001，Issue #6809）。

背景：db_lock 长持有采样与网关 5xx 计数此前只活在日志里，12-14 23:53 起的事故
（10min 峰值 7,100 条 5xx、claim 单次持锁 365s）全程零告警零建单。本迁移补
窗口桶聚合表与事故台账表；只存聚合值，不落原始采样（风暴期写入自放大）。

归属：两张表都归 insight 域（写路径 ``metric_rollup.py`` / ``alerts.py`` 同域读写），
故 ``domains=("insight",)``。取号 202612150001：源内已登记号最大值为
202612130001，本号在源内与各库台账均未占用（同号异名会被台账判「已执行」而
永久跳过，见 #3759 取号口径）。

幂等：``CREATE TABLE IF NOT EXISTS``；新装库口径由 ``db_setup._NEW_TABLES``
登记同一批 DDL 常量保证（两侧引用同一常量，不各写一份）。
"""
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
    """在 owner 域（insight）库建两张表；幂等，失败抛出（不吞、不盖章）。"""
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
    log.info("202612150001 事故观测表就绪：grape_t_obs_incident_windows / "
             "grape_t_obs_incident_issues")


def verify_incident_tables() -> None:
    """后置校验：两张表都在位才盖章；缺任意一张抛错（不盖章，下次启动重试）。"""
    from src.kernel.session_manager import db, db_lock

    missing = []
    with db_lock:
        c = db.cursor()
        for name in ("grape_t_obs_incident_windows", "grape_t_obs_incident_issues"):
            if not _table_exists(c, name):
                missing.append(name)
    if missing:
        raise RuntimeError(
            f"202612150001 post_check 未收敛：缺表 {', '.join(missing)}（不盖章，下次启动重试）"
        )
    log.info("202612150001 post_check 通过：事故观测两张表在位")
