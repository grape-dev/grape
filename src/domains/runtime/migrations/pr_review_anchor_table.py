from __future__ import annotations

from src.domains.runtime.pr_review_anchor import TABLE

VERSION = "202612160007"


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
        c.execute(ds._PR_REVIEW_ANCHOR_DDL)
        conn.commit()
    log.info(f"Ensured table {TABLE} (Issue #6859)")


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
    log.info(f"{VERSION} post_check 通过：{TABLE} 在位")


MIGRATION = {
    "version": VERSION,
    "name": "issue6859-pr-review-anchor-table",
    "kind": "safe",
    "fn": create_table,
    "domains": ("runtime",),
    "post_check": verify_table,
}
