from __future__ import annotations

TABLE = "grape_t_system_llm_credentials"
VERSION = "202612290003"
NAME = "ensure-system-llm-credentials-table"


def _ddl() -> str:
    from src.domains.mgmt.schema_ddl import SANDBOX_CONFIG_DDL

    return dict(SANDBOX_CONFIG_DDL)[TABLE]


def _target_conn(conn=None):
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as process_db

    return conn if conn is not None else ds._migration_conn("mgmt", default=process_db)


def ensure_table(conn=None) -> str:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db_lock

    target = _target_conn(conn)
    with db_lock:
        c = target.cursor()
        if ds._owned_skip(TABLE, "create system llm credentials table"):
            return "skipped"
        if ds._base_table_present(c, TABLE):
            return "present"
        c.execute(_ddl())
        target.commit()
    log.info(f"{VERSION}: {TABLE} 缺表补建完成")
    return "created"


def verify_table(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db_lock

    target = _target_conn(conn)
    with db_lock:
        c = target.cursor()
        if ds._owned_skip(TABLE, "post_check"):
            return
        if not ds._base_table_present(c, TABLE):
            raise RuntimeError(
                f"{VERSION} post_check 未收敛：{TABLE} 缺表（不盖章，下次启动重试）")


MIGRATION = {
    "version": VERSION,
    "name": NAME,
    "kind": "safe",
    "fn": ensure_table,
    "domains": ("mgmt",),
    "post_check": verify_table,
}
