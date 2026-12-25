"""Issue #6859：逐 (repo, PR) 审查锚点表（grape_t_pr_review_anchor）。

新装库由 ``src/domains/runtime/schema_ddl.py::_PR_REVIEW_ANCHOR_DDL`` 随首跑建表；
存量库（已盖 legacy-stamp，不再跑 ``_create_tables``）靠本登记式迁移补建。归属
runtime（``configs/table_ownership.json``），连接走 runtime owner 库。

幂等：``CREATE TABLE IF NOT EXISTS`` 可重复执行；post_check 断言表在位才盖章，
否则抛错不盖章、下次启动重试（Issue #3648 建表迁移口径）。
"""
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
