from __future__ import annotations

from src.domains.mgmt.schema_ddl import (
    _INSTALL_HOSTS_DDL,
    _INSTALL_RECORDS_DDL,
    _INSTALL_RECORDS_IDX_DDL,
    _INSTALL_RECORDS_STATUS_IDX_DDL,
)

HOSTS_TABLE = "grape_t_install_hosts"
RECORDS_TABLE = "grape_t_install_records"

HOSTS_COLUMNS = (
    "id", "name", "credential_id",
    "max_instances", "platform", "enabled",
    "current_instances",
    "last_install_at", "last_error", "created_at",
)
RECORDS_COLUMNS = (
    "id", "owner_name", "host_id",
    "credential_id",
    "token_cipher",
    "device_name", "status", "exit_code", "failure_reason", "log_excerpt",
    "created_at", "dispatched_at", "finished_at",
)


def ensure_install_pool_tables() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(HOSTS_TABLE) or _own.should_skip(RECORDS_TABLE):
            log.info(f"[DDL_SKIP] install-pool tables: owned by mgmt, skipped in this domain")
            return
    except Exception as _e:
        log.warning(f"table_ownership unavailable, treating install-pool tables as own-domain: {_e}")

    with db_lock:
        c = db.cursor()
        c.execute(_INSTALL_HOSTS_DDL)
        c.execute(_INSTALL_RECORDS_DDL)
        c.execute(_INSTALL_RECORDS_IDX_DDL)
        c.execute(_INSTALL_RECORDS_STATUS_IDX_DDL)
        db.commit()


def verify_install_pool_tables() -> None:
    from src.kernel.session_manager import db as conn
    from src.kernel.ddl_safety import table_info_rows

    cur = conn.cursor()
    for table, columns in ((HOSTS_TABLE, HOSTS_COLUMNS), (RECORDS_TABLE, RECORDS_COLUMNS)):
        rows = table_info_rows(cur, table) or []
        present = {r[1] for r in rows}
        if not present:
            raise RuntimeError(
                f"{table} not created (post-check failed; not stamped, retried next startup)")
        missing = [col for col in columns if col not in present]
        if missing:
            raise RuntimeError(
                f"{table} missing columns {missing} (post-check failed; not stamped, "
                f"retried next startup)")
