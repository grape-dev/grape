from __future__ import annotations

TABLE = "grape_t_task_commit_bindings"


def create_table(conn=None) -> None:
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.config import log

    if conn is None:
        from src.kernel.session_manager import db

        conn = db
    conn = ds._migration_conn("runtime", default=conn)
    with (ds.db_lock if conn is ds.db else nullcontext()):
        c = conn.cursor()
        c.execute(ds._AGENT_TASK_COMMIT_BINDINGS_DDL)
        conn.commit()
    log.info(f"Ensured table {TABLE} (Issue #6158)")


def verify_table(conn=None) -> None:
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.config import log

    if conn is None:
        from src.kernel.session_manager import db

        conn = db
    conn = ds._migration_conn("runtime", default=conn)
    with (ds.db_lock if conn is ds.db else nullcontext()):
        if not ds._table_present(conn.cursor(), TABLE):
            raise RuntimeError(
                f"{TABLE} 缺失（建表迁移未生效，不盖章，下次启动重试）")
    log.info(f"202612080002 post_check 通过：{TABLE} 在位")


MIGRATION = {
    "version": "202612080002",
    "name": "issue6158-task-commit-bindings-table",
    "kind": "safe",
    "fn": create_table,
    "domains": ("runtime",),
    "post_check": verify_table,
}
