from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

TABLE = "runtime_credentials"

COLUMNS = (
    ("credential_rejected_at", "TEXT DEFAULT ''"),
    ("credential_reject_reason", "TEXT DEFAULT ''"),
    ("credential_state_reset_at", "TEXT DEFAULT ''"),
)


def _runtime_db_and_lock(conn: Any = None):
    from src.kernel.owner_db import db_pair

    target, lock = db_pair("runtime")
    return (conn if conn is not None else target), lock


def _assert_owner_base_table(c) -> None:
    from src.kernel.ddl_safety import NonOwnerObject, default_is_base_table, table_exists

    if not table_exists(c, TABLE) or not default_is_base_table(c, TABLE):
        raise NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），凭据拒绝状态列由 runtime 库补齐")


def _invalidate_schema_cache(target) -> None:
    try:
        from src.domains.runtime.schema_probe import (
            bump_schema_epoch, invalidate_schema_cache)

        reason = f"credential_reject_state_columns:{TABLE}"
        bump_schema_epoch(target, reason)
        invalidate_schema_cache(reason)
    except Exception as e:
        log.warning(f"schema cache invalidation failed after credential reject "
                    f"state migration: {e}")


def add_credential_reject_state_columns(conn: Any = None) -> None:
    from src.kernel.ddl_safety import ensure_column

    target, lock = _runtime_db_and_lock(conn)
    with lock:
        c = target.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        target.commit()
    _invalidate_schema_cache(target)


def verify_credential_reject_state_columns(conn: Any = None) -> None:
    from src.kernel.ddl_safety import table_columns

    target, _lock = _runtime_db_and_lock(conn)
    c = target.cursor()
    _assert_owner_base_table(c)
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    missing = [col for col, _ddl in COLUMNS if col.lower() not in cols]
    if missing:
        raise RuntimeError(
            f"202612250009 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202612250009 post_check 通过：{TABLE} 凭据拒绝状态列在位")


MIGRATION = {
    "version": "202612250009",
    "name": "issue8051-runtime-credential-reject-state",
    "kind": "safe",
    "fn": add_credential_reject_state_columns,
    "domains": ("runtime",),
    "post_check": verify_credential_reject_state_columns,
}
