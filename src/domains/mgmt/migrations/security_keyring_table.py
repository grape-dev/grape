from __future__ import annotations

from src.kernel.security_keyring_store import (
    TABLE_DDL,
    TABLE_NAME,
    MIGRATION_VERSION,
)

REQUIRED_COLUMNS = ("id", "key_name", "value", "updated_at")


def _mgmt_db():
    from src.kernel.owner_db import db_pair
    return db_pair("mgmt")


def ensure_table() -> None:
    db, lock = _mgmt_db()
    with lock:
        c = db.cursor()
        c.execute(TABLE_DDL)
        db.commit()


def verify_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    db, lock = _mgmt_db()
    with lock:
        c = db.cursor()
        cols = {str(col).lower() for col in (table_columns(c, TABLE_NAME) or [])}
    missing = set(REQUIRED_COLUMNS) - cols
    if missing:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE_NAME} 缺列 {sorted(missing)}")
    log.info(f"{MIGRATION_VERSION} post_check 通过：{TABLE_NAME} 在位")
