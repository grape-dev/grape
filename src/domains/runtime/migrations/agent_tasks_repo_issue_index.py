from __future__ import annotations

TABLE = "agent_tasks"
INDEX_NAME = "idx_agent_tasks_repo_issue"
INDEX_MYSQL = (
    "CREATE INDEX idx_agent_tasks_repo_issue "
    "ON agent_tasks(repo_key(191), issue_id(191))")
INDEX_SQLITE = (
    "CREATE INDEX IF NOT EXISTS idx_agent_tasks_repo_issue "
    "ON agent_tasks(repo_key, issue_id)")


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
                   for r in c.execute(f"PRAGMA index_list('{table}')").fetchall())
    except Exception:
        return False


def ensure_agent_tasks_repo_issue_index() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip("agent_tasks"):
            log.info(f"[DDL_SKIP] `{'agent_tasks'}`: 归属 runtime，非本域跳过建索引")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    from src.api.db_setup import _mysql_backend
    with db_lock:
        c = db.cursor()
        if _index_present(c, "agent_tasks", INDEX_NAME):
            log.info(f"{INDEX_NAME} 已在位，跳过（幂等）")
        else:
            try:
                if _mysql_backend():
                    c.execute("CREATE INDEX idx_agent_tasks_repo_issue "
                              "ON agent_tasks(repo_key(191), issue_id(191))")
                else:
                    c.execute("CREATE INDEX IF NOT EXISTS idx_agent_tasks_repo_issue "
                              "ON agent_tasks(repo_key, issue_id)")
            except Exception as e:  # noqa: BLE001
                if "1061" in str(e) or "already exists" in str(e).lower():
                    log.info(f"{INDEX_NAME} 已存在（1061），视为建成")
                else:
                    db.rollback()
                    raise
        db.commit()
    log.info(f"202612150002 {INDEX_NAME} 已在 owner 域（runtime）就位")


def verify_agent_tasks_repo_issue_index() -> None:
    from src.kernel.session_manager import db as conn

    cur = conn.cursor()
    rows = cur.execute(f"PRAGMA index_list({TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    if INDEX_NAME not in names:
        raise RuntimeError(
            f"索引 {INDEX_NAME} 未在 {TABLE} 上建立（后置校验失败；不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612150002",
    "name": "issue6864-agent-tasks-repo-issue-index",
    "kind": "safe",
    "fn": ensure_agent_tasks_repo_issue_index,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_repo_issue_index,
}
