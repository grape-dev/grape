from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

TABLE = "user_credentials"

COLUMNS = (
    ("health", "VARCHAR(32)"),
    ("health_reason", "VARCHAR(255)"),
    ("checked_at", "VARCHAR(40)"),
)


def add_credential_health_columns(conn: Any = None) -> None:
    from src.api import db_setup as ds

    target = conn if conn is not None else ds.db
    with ds.db_lock:
        c = target.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），健康列由 mgmt 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        target.commit()


def verify_credential_health_columns(conn: Any = None) -> None:
    from src.api import db_setup as ds

    target = conn if conn is not None else ds.db
    cols = {r[1] for r in target.cursor().execute(f"PRAGMA table_info({TABLE})").fetchall()}
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202612120002 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202612120002 post_check 通过：{TABLE} 凭据健康列在位")


MIGRATION = {
    "version": "202612120002",
    "name": "issue6677-user-credential-health-columns",
    "kind": "safe",
    "fn": add_credential_health_columns,
    "domains": ("mgmt",),
    "post_check": verify_credential_health_columns,
}
