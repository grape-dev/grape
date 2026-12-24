from __future__ import annotations

from src.domains.mgmt.migrations.install_pool_tables import HOSTS_TABLE

COLUMN = "last_server_url"
COLUMN_DDL = "TEXT NOT NULL DEFAULT ''"


def ensure_install_host_server_url() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(HOSTS_TABLE):
            log.info(f"[DDL_SKIP] {HOSTS_TABLE}.{COLUMN}: owned by mgmt, skipped in this domain")
            return
    except Exception as _e:
        log.warning(f"table_ownership unavailable, treating {HOSTS_TABLE} as own-domain: {_e}")

    with db_lock:
        c = db.cursor()
        ensure_column(c, HOSTS_TABLE, COLUMN, COLUMN_DDL)
        db.commit()


def verify_install_host_server_url() -> None:
    from src.kernel.ddl_safety import table_info_rows
    from src.kernel.session_manager import db as conn

    present = {row[1] for row in (table_info_rows(conn.cursor(), HOSTS_TABLE) or [])}
    if not present:
        raise RuntimeError(f"{HOSTS_TABLE} missing (post-check failed; not stamped)")
    if COLUMN not in present:
        raise RuntimeError(
            f"{HOSTS_TABLE}.{COLUMN} missing after migration (post-check failed; not stamped, "
            f"retried next startup)")
