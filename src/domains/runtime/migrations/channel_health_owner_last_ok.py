from __future__ import annotations

TABLE = "grape_t_channel_health"
COLUMNS = (
    ("owner_id", "VARCHAR(36) NOT NULL DEFAULT ''"),
    ("last_ok_at", "DOUBLE NOT NULL DEFAULT 0"),
)


def add_owner_last_ok_columns(conn=None) -> None:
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
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_owner_last_ok_columns(conn=None) -> None:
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
