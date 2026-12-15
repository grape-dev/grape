"""grape_t_issue_external_sync.trigger_pipeline 建单派发意图列（迁移 202612130003，Issue #6715）。

外部建单超时降级时，请求周期只落 pending 补挂行；`trigger_pipeline=false` 的
「不派发」意图若不随行持久化，后台 `_finish_external_sync_row` 补挂成功后会无条件
把 stage 切到 vod 并 run_pipeline，挂单仍被拉起。本列让补挂 finalize 读回建单意图：
false → 建档写 no_dispatch=1、保持 stage=created、跳过 run_pipeline。

新装库由 ``issue_external_sync._DDL`` 直接带列，本迁移只服务存量库（202612070007
已盖 stamp 的库不会执行其建表逻辑，需在此显式补列）。
"""
from __future__ import annotations

TABLE = "grape_t_issue_external_sync"
COLUMN = "trigger_pipeline"
COLUMN_DDL = "INTEGER NOT NULL DEFAULT 1"


def add_external_sync_trigger_pipeline(conn=None) -> None:
    """幂等补 ``trigger_pipeline`` 列（owner 域=runtime）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202612130003: {TABLE} 在本库非基表，列由 runtime owner 库补齐")
            return
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_external_sync_trigger_pipeline(conn=None) -> None:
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
                f"202612130003 post_check 未收敛：{TABLE}.{COLUMN} 缺失"
                f"（不盖章，下次启动重试）")
    log.info(f"202612130003 post_check 通过：{TABLE}.{COLUMN} 在位")