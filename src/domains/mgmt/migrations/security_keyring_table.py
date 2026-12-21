"""mgmt 域安全密钥环表迁移（202612200001）。

仅负责在 mgmt 域创建自有表 ``grape_t_security_keyring``（UUID 主键 + ``key_name`` 唯一），
不读取/连接 runtime 域数据库（A11：跨域遗留行搬运改为运维一次性导出/导入，
见 ``scripts/migrate_legacy_security_keyring.py`` 与
``docs/security/credential-key-separation.md``）。
"""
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
    """迁移正文：只在 mgmt 自有库幂等建表（不访问 runtime 域）。"""
    db, lock = _mgmt_db()
    with lock:
        c = db.cursor()
        c.execute(TABLE_DDL)
        db.commit()


def verify_table() -> None:
    """post_check：mgmt 表存在且关键列齐备，否则不盖章。"""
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
