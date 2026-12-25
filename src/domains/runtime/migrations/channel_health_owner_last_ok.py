from __future__ import annotations

TABLE = "grape_t_channel_health"
COLUMNS = (
    ("owner_id", "VARCHAR(36) NOT NULL DEFAULT ''"),
    ("last_ok_at", "DOUBLE NOT NULL DEFAULT 0"),
)


def add_owner_last_ok_columns(conn=None) -> None:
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
