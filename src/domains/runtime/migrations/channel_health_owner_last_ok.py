"""grape_t_channel_health 归属人与可用性列补列（迁移 202612110002，Issue #6662）。

渠道健康表原本只有暂停/告警状态，没有归属人与「最近一次成功」事实：

- ``owner_id VARCHAR(36) DEFAULT ''``：安装绑定的归属人，firing 时用于闭环通知；
- ``last_ok_at DOUBLE DEFAULT 0``：最近一次成功轮询/投递时间，可用性以此派生，
  暂停态过期（stale）不再被当作可用。

新装库由 ``runtime/schema_ddl._CHANNEL_HEALTH_DDL`` 直接带列，本迁移只服务存量库
（legacy 轨道已盖 stamp，不会执行）。归属 runtime（configs/table_ownership.json），
注册由 src/api/db_setup.py 引导器做。

失败语义（对齐 202612090002）：非 owner 库（表缺失/跨库只读视图）→ 抛
``NonOwnerObject``，执行器跳过且不盖章，由 owner 库收敛后下次启动重试；
域守卫跳过同样拒绝静默（``raise_on_guard=True``）；post_check 探列齐全才盖章。

IM 引擎实际读写的库（MySQL 下 ``GRAPE_IM_DB_NAME`` 独立库）由
scripts/migrations/011_channel_health_owner_last_ok.py 在引擎连接上补列，
不依赖本迁移。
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
    from src.kernel.ddl_safety import NonOwnerObject
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE):
            raise NonOwnerObject(
                f"{TABLE} 不在本库（非 owner 域），owner_id/last_ok_at "
                f"由 runtime owner 库补齐后本域才会出现")
        if not ds._is_base_table(c, TABLE):
            raise NonOwnerObject(
                f"{TABLE} 在本库非基表（视图），owner_id/last_ok_at "
                f"由 runtime owner 库补列并重建视图")
        for col, ddl in COLUMNS:
            # raise_on_guard=True：本进程非属主时拒绝静默跳过——列没补却盖章，
            # 该号此后永久跳过（Issue #6816 收口口径）。
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_owner_last_ok_columns(conn=None) -> None:
    """后置校验：两列齐全才盖章（Issue #3648 口径）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.ddl_safety import NonOwnerObject
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE):
            raise NonOwnerObject(
                f"{TABLE} 不在本库（非 owner 域），列由 owner 库补齐，"
                f"本库不盖章")
        if not ds._is_base_table(c, TABLE):
            raise NonOwnerObject(
                f"{TABLE} 在本库非基表（视图），列由 owner 库补齐，本库不盖章")
        missing = [col for col, _ddl in COLUMNS
                   if not ds._uc_has_column(c, TABLE, col)]
        if missing:
            raise RuntimeError(
                f"202612110002 post_check 未收敛：{TABLE} 缺列 {missing}"
                f"（不盖章，下次启动重试）")
    log.info(f"202612110002 post_check 通过：{TABLE} owner_id/last_ok_at 在位")
