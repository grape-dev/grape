"""issue.no_dispatch 建单抑制标记列（迁移 202612130002，Issue #6715）。

建单入口 `trigger_pipeline=false` 必须把「不派发」意图持久化到 issue 卡片行，否则
平台建单后 VCS 回投的 issue_opened 回声仍会按默认场景派发首个节点。派发入口读此
标记即跳过，挂单显式触发时清除。

新装库由 ``runtime/schema_ddl._ISSUE_DDL`` 直接带列，本迁移只服务存量库（legacy
轨道已盖 stamp，不会执行）。归属 runtime（configs/table_ownership.json）。
"""
from __future__ import annotations

TABLE = "issue"
COLUMN = "no_dispatch"
COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"


def add_issue_no_dispatch(conn=None) -> None:
    """幂等补 ``issue.no_dispatch``（owner 域=runtime）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202612130002: {TABLE} 在本库非基表，列由 runtime owner 库补齐")
            return
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_issue_no_dispatch(conn=None) -> None:
    """后置校验：列齐全才盖章（Issue #3648 口径）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            return
        if not ds._uc_has_column(c, TABLE, COLUMN):
            raise RuntimeError(
                f"202612130002 post_check 未收敛：{TABLE}.{COLUMN} 缺失"
                f"（不盖章，下次启动重试）")
    log.info(f"202612130002 post_check 通过：{TABLE}.{COLUMN} 在位")