from __future__ import annotations

TABLE = "agent_tasks"
INDEX_NAME = "idx_agent_tasks_run_repo_lower_status"
INDEX_SQLITE = (
    f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
    "ON agent_tasks(runtime_id, LOWER(repo_key), status)")


def _physical_table_name(logical: str) -> str:
    from src.kernel import db as _db
    return _db.table(_db.TABLE_REGISTRY.get(logical, _db.SCHEMA_RUNTIME), logical)


def _index_present(c, table: str, index_name: str) -> bool:
    try:
        from src.api.db_setup import _mysql_backend
        if _mysql_backend():
            row = c.execute(
                "SELECT 1 FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? LIMIT 1",
                (table, index_name)).fetchone()
            return bool(row)
        return any(r[1] == index_name
                   for r in c.execute(
                       f"PRAGMA index_list('{_physical_table_name(table)}')").fetchall())
    except Exception:
        return False


def ensure_agent_tasks_repo_lower_index() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock
    from src.api.db_setup import _mysql_backend

    if _mysql_backend():
        log.info(f"[DDL] {INDEX_NAME} 跳过：MySQL 表达式键不支持 TEXT 列（生成列属 Out of Scope）")
        return

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip("agent_tasks"):
            log.info(f"[DDL_SKIP] `{'agent_tasks'}`: 归属 runtime，非本域跳过建索引")
            return
    except Exception as e:
        log.warning(f"table_ownership 不可用，按本域处理建索引: {e}")

    with db_lock:
        c = db.cursor()
        if _index_present(c, "agent_tasks", INDEX_NAME):
            log.info(f"{INDEX_NAME} 已在位，跳过（幂等）")
        else:
            try:
                c.execute("CREATE INDEX IF NOT EXISTS idx_agent_tasks_run_repo_lower_status "
                          "ON agent_tasks(runtime_id, LOWER(repo_key), status)")
            except Exception as e:  # noqa: BLE001
                _msg = str(e).lower()
                if "already exists" in _msg or "1061" in _msg:
                    log.info(f"{INDEX_NAME} 已存在，视为建成")
                else:
                    db.rollback()
                    raise
        db.commit()
    log.info(f"202612170008 {INDEX_NAME} 已在 owner 域（runtime）就位")


def verify_agent_tasks_repo_lower_index() -> None:
    from src.kernel.session_manager import db as conn
    from src.api.db_setup import _mysql_backend

    if _mysql_backend():
        return
    cur = conn.cursor()
    if not _index_present(cur, "agent_tasks", INDEX_NAME):
        raise RuntimeError(
            f"索引 {INDEX_NAME} 未在 {'agent_tasks'} 上建立（后置校验失败；不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612170008",
    "name": "issue7246-agent-tasks-repo-lower-index",
    "kind": "safe",
    "fn": ensure_agent_tasks_repo_lower_index,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_repo_lower_index,
}
