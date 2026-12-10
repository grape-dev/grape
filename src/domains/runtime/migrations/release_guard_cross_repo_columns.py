from __future__ import annotations

TABLE = "grape_t_release_guard_cross_issue_audit"
COLUMNS = (
    ("source_repo_key", "VARCHAR(255) DEFAULT ''"),
    ("target_repo_key", "VARCHAR(255) DEFAULT ''"),
)


def _columns(conn) -> set[str]:
    from src.api import db_setup as ds

    c = conn.cursor()
    if ds._mysql_backend():
        c.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name=%s",
            (TABLE,),
        )
        return {r[0] for r in c.fetchall()}
    return {r[1] for r in c.execute(f"PRAGMA table_info({TABLE})").fetchall()}


def add_cross_repo_columns(conn=None) -> None:
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = ds._migration_conn("runtime", default=db)
    with (db_lock if conn is db else nullcontext()):
        if not _columns(conn):
            from src.domains.runtime.migrations.release_guard_audit_table import (
                _DDL, _INDEXES,
            )

            c = conn.cursor()
            c.execute(_DDL)
            for idx in _INDEXES:
                try:
                    c.execute(idx)
                except Exception:  # noqa: BLE001 - 索引名冲突不影响建表
                    pass
        c = conn.cursor()
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, force=True)
        conn.commit()


def verify_cross_repo_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = ds._migration_conn("runtime", default=db)
    cols = _columns(conn)
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202612070003 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202612070003 post_check 通过：{TABLE} source/target repo_key 两列在位")


MIGRATION = {
    "version": "202612070003",
    "name": "release-guard-audit-cross-repo-columns",
    "kind": "safe",
    "fn": add_cross_repo_columns,
    "domains": ("runtime",),
    "post_check": verify_cross_repo_columns,
}
