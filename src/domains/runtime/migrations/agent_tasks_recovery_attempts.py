"""agent_tasks.recovery_attempts 统一恢复预算（迁移 202612140002，Issue #6670）。

no-session 扫描器与 no-progress 判死路径此前各用一套计数：前者读通用 ``attempts``，
后者按 errors 里的 ``NO_PROGRESS_REQUEUE`` 条目计数。两条路径互相消耗对方额度，任务会在
双方上限都未到之前被判死。本列记录两条路径共享的重派次数，任一路径重派都 +1、终态判定
都读它。

- 新装库由 ``runtime/schema_ddl._AGENT_TASKS_DDL`` 直接带列，本迁移只服务存量库。
- 非 owner 库的 agent_tasks 是跨库视图，跳过等 runtime owner 库收敛。
"""
from __future__ import annotations

from src.kernel.config import log

TABLE = "agent_tasks"
COLUMN = "recovery_attempts"
COLUMN_DDL = "INTEGER DEFAULT 0"


def add_recovery_attempts_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202612140002: {TABLE} 在本库非基表，{COLUMN} 由 runtime owner 库补齐")
            return
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_recovery_attempts_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            return
        if not ds._uc_has_column(c, TABLE, COLUMN):
            raise RuntimeError(
                f"202612140002 post_check 未收敛：缺列 {TABLE}.{COLUMN}（不盖章，下次启动重试）")
    log.info(f"202612140002 post_check 通过：{TABLE}.{COLUMN} 在列")