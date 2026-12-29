from __future__ import annotations

from src.kernel.account_mirror_fields import (
    ACCOUNT_COLUMNS,
    LEDGER_COLUMNS,
    MIRROR_TABLES,
)

_ACCOUNT_COLUMN_DDL = {
    "id": "VARCHAR(64) PRIMARY KEY",
    "username": "TEXT",
    "email": "TEXT",
    "email_source": "TEXT",
    "nickname": "TEXT",
    "avatar_url": "TEXT",
    "status": "TEXT",
    "token_version": "INTEGER DEFAULT 0",
    "email_verified": "INTEGER DEFAULT 0",
    "email_is_placeholder": "INTEGER DEFAULT 0",
    "created_by_oauth": "INTEGER DEFAULT 0",
    "last_active_at": "VARCHAR(64) DEFAULT ''",
    "last_login_at": "VARCHAR(64) DEFAULT ''",
    "created_at": "VARCHAR(64) DEFAULT ''",
    "updated_at": "VARCHAR(64) DEFAULT ''",
}

_LEDGER_COLUMN_DDL = (
    ("id", "VARCHAR(64) PRIMARY KEY"),
    ("action", "VARCHAR(16) NOT NULL DEFAULT 'insert'"),
    ("pre_image", "TEXT"),
    ("mirrored_at", "VARCHAR(40) NOT NULL DEFAULT ''"),
    ("reverted_at", "VARCHAR(40) NOT NULL DEFAULT ''"),
    ("revert_status", "VARCHAR(24) NOT NULL DEFAULT ''"),
    ("revert_error", "TEXT"),
)


def account_table_ddl(table: str) -> str:
    cols = ", ".join(f"{c} {_ACCOUNT_COLUMN_DDL[c]}" for c in ACCOUNT_COLUMNS)
    return f"CREATE TABLE IF NOT EXISTS {table} ({cols})"


def ledger_table_ddl(table: str) -> str:
    cols = ", ".join(f"{name} {ddl}" for name, ddl in _LEDGER_COLUMN_DDL)
    return f"CREATE TABLE IF NOT EXISTS {table} ({cols})"


def _migration_conn(domain: str):
    from src.api import db_setup as _ds

    return _ds._migration_conn(domain)


def ensure_tables(domain: str) -> None:
    account_table = MIRROR_TABLES[domain]
    from src.kernel.account_mirror_fields import LEDGER_TABLE

    conn = _migration_conn(domain)
    cur = conn.cursor()
    try:
        cur.execute(account_table_ddl(account_table))
        cur.execute(ledger_table_ddl(LEDGER_TABLE))
        conn.commit()
    finally:
        cur.close()


def verify_tables(domain: str) -> None:
    from src.kernel.account_mirror_fields import LEDGER_TABLE
    from src.kernel.ddl_safety import table_columns

    account_table = MIRROR_TABLES[domain]
    conn = _migration_conn(domain)
    cur = conn.cursor()
    try:
        for table, columns in (
            (account_table, ACCOUNT_COLUMNS),
            (LEDGER_TABLE, LEDGER_COLUMNS),
        ):
            present = set(table_columns(cur, table))
            missing = [c for c in columns if c not in present]
            if not present or missing:
                raise RuntimeError(
                    f"{domain} account mirror post_check failed: "
                    f"{table} missing columns {missing}"
                )
    finally:
        cur.close()