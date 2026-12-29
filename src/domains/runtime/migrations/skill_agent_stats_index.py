"""skill 按 agent_type 统计的查询索引（迁移 202612270003，Issue #7861）。"""
from __future__ import annotations

VERSION = "202612270003"
TABLE = "skill"
INDEX_NAME = "idx_skill_agent_stats"

INDEX_SQLITE = (
    f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
    "ON skill(scope, owner_id, is_active, agent_type)"
)
INDEX_MYSQL = (
    f"CREATE INDEX {INDEX_NAME} "
    "ON skill(scope(191), owner_id(191), is_active, agent_type(191))"
)


def _db_setup():
    from src.api import db_setup
    return db_setup


def ensure_skill_agent_stats_index() -> None:
    from contextlib import nullcontext
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    ds = _db_setup()
    conn = ds._migration_conn("runtime", default=db)
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        if ds._mysql_backend():
            if not ds._index_present(c, TABLE, INDEX_NAME):
                try:
                    c.execute(INDEX_MYSQL)
                except Exception as exc:
                    if "1061" in str(exc) or "already exists" in str(exc).lower():
                        log.info(f"{INDEX_NAME} already exists; treating as created")
                    else:
                        conn.rollback()
                        raise
        else:
            try:
                c.execute(INDEX_SQLITE)
            except Exception:
                conn.rollback()
                raise
        conn.commit()
    log.info(f"{VERSION}: ensured index {INDEX_NAME} on {TABLE}")


def verify_skill_agent_stats_index() -> None:
    from src.kernel.session_manager import db as _db

    ds = _db_setup()
    conn = ds._migration_conn("runtime", default=_db)
    c = conn.cursor()
    if not ds._index_present(c, TABLE, INDEX_NAME):
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{TABLE} 缺索引 {INDEX_NAME}（不盖章，下次启动重试）")


MIGRATION = {
    "version": VERSION,
    "name": "issue7861-skill-agent-stats-index",
    "kind": "safe",
    "fn": ensure_skill_agent_stats_index,
    "domains": ("runtime",),
    "post_check": verify_skill_agent_stats_index,
}
