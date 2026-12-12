"""grape_t_channel_health 归属人与可用性列补列（迁移 202612110002，Issue #6662）。

渠道健康表原本只有暂停/告警状态，没有归属人与「最近一次成功」事实：

- ``owner_id VARCHAR(36) DEFAULT ''``：安装绑定的归属人，firing 时用于闭环通知；
- ``last_ok_at DOUBLE DEFAULT 0``：最近一次成功轮询/投递时间，可用性以此派生，
  暂停态过期（stale）不再被当作可用。

新装库由 ``runtime/schema_ddl._CHANNEL_HEALTH_DDL`` 直接带列，本迁移只服务存量库
（legacy 轨道已盖 stamp，不会执行）。归属 runtime（configs/table_ownership.json），
注册由 src/api/db_setup.py 引导器做。

失败语义（对齐 202612090002）：非 owner 库（表缺失/跨库只读视图）→ 跳过不盖章，
由 runtime 库收敛后下次启动重试；post_check 探列齐全才盖章。
"""
from __future__ import annotations

TABLE = "grape_t_channel_health"
COLUMNS = (
    ("owner_id", "VARCHAR(36) NOT NULL DEFAULT ''"),
    ("last_ok_at", "DOUBLE NOT NULL DEFAULT 0"),
)


def add_owner_last_ok_columns(conn=None) -> None:
    """幂等补 ``owner_id`` / ``last_ok_at``（owner 域=runtime）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202612110002: {TABLE} 在本库非基表，列由 runtime owner 库补齐")
            return
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_owner_last_ok_columns(conn=None) -> None:
    """后置校验：两列齐全才盖章（Issue #3648 口径）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            return
        missing = [col for col, _ddl in COLUMNS
                   if not ds._uc_has_column(c, TABLE, col)]
        if missing:
            raise RuntimeError(
                f"202612110002 post_check 未收敛：{TABLE} 缺列 {missing}"
                f"（不盖章，下次启动重试）")
    log.info(f"202612110002 post_check 通过：{TABLE} owner_id/last_ok_at 在位")
