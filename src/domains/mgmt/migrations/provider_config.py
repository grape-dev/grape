from __future__ import annotations

TABLE = "grape_t_sandbox_provider_config"

COLUMNS = (
    ("name", "VARCHAR(191) NOT NULL DEFAULT ''"),
    ("validation_status", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("validation_error", "VARCHAR(512) NOT NULL DEFAULT ''"),
    ("validated_at", "VARCHAR(64) NOT NULL DEFAULT ''"),
)


def _assert_owner_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(f"{TABLE} 不在本库或是视图（非 owner 域）")


def ensure_provider_config(conn=None) -> None:
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_table(c)
        for col, ddl in COLUMNS:
            ensure_column(c, TABLE, col, ddl, allow_copy=True, strict=True,
                          raise_on_guard=True)
        conn.commit()


def verify_provider_config(conn=None) -> None:
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    missing = [col for col, _ddl in COLUMNS
               if col not in set(table_columns(conn.cursor(), TABLE))]
    if missing:
        raise RuntimeError(f"202612230006 post_check 未收敛：{TABLE} 缺列 {missing}")


MIGRATION = {
    "version": "202612230006",
    "name": "provider-config-name-and-validation",
    "kind": "safe",
    "fn": ensure_provider_config,
    "domains": ("mgmt",),
    "post_check": verify_provider_config,
}
