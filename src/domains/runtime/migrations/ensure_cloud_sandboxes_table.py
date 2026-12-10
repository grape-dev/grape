from __future__ import annotations

_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_cloud_sandboxes (
    id TEXT PRIMARY KEY,
    issue_id VARCHAR(255) NOT NULL,
    repo_key VARCHAR(255) NOT NULL,
    sandbox_id VARCHAR(255) NOT NULL,
    provider VARCHAR(64) NOT NULL,
    provider_id TEXT DEFAULT '',
    state VARCHAR(32) DEFAULT 'creating',
    sandbox_url VARCHAR(512) DEFAULT '',
    created_at TEXT,
    last_refresh_at TEXT,
    agent_installed INTEGER DEFAULT 0,
    kill_attempts INTEGER DEFAULT 0,
    task_id VARCHAR(255) DEFAULT '',
    stage VARCHAR(64) DEFAULT '',
    expire_at VARCHAR(32) DEFAULT '',
    attempt INTEGER DEFAULT 0,
    created_by INTEGER DEFAULT 0,
    template_id VARCHAR(255) DEFAULT '',
    template_name VARCHAR(255) DEFAULT '',
    engine_type VARCHAR(64) DEFAULT '',
    last_error TEXT DEFAULT '',
    UNIQUE(sandbox_id)
)
"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_cloud_sandboxes_repo ON grape_t_cloud_sandboxes(repo_key)",
    "CREATE INDEX IF NOT EXISTS idx_cloud_sandboxes_state ON grape_t_cloud_sandboxes(state)",
    "CREATE INDEX IF NOT EXISTS idx_cloud_sandboxes_task ON grape_t_cloud_sandboxes(task_id)",
)

INDEX_NAMES = (
    "idx_cloud_sandboxes_repo",
    "idx_cloud_sandboxes_state",
    "idx_cloud_sandboxes_task",
)


def ensure_cloud_sandboxes_table() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip("grape_t_cloud_sandboxes"):
            log.info("[DDL_SKIP] `grape_t_cloud_sandboxes`: 归属 runtime，非本域跳过建表")
            return
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理（本模块即 runtime）
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

    with db_lock:
        c = db.cursor()
        c.execute(_DDL)
        for idx in _INDEXES:
            try:
                c.execute(idx)
            except Exception as exc:  # noqa: BLE001 - 索引名冲突等不影响建表
                log.warning(f"202611240004 建索引跳过: {exc}")
        db.commit()
    log.info("202611240004 grape_t_cloud_sandboxes 已在 owner 域（runtime）就位")


def _postcheck_cloud_sandboxes(conn=None) -> list:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    cur = conn.cursor()
    rows = cur.execute("PRAGMA table_info(grape_t_cloud_sandboxes)").fetchall()
    if not rows:
        raise RuntimeError(
            "202611240004 post_check 未收敛：grape_t_cloud_sandboxes 表不存在"
            "（不盖章，下次启动重试；撞号时进 reconcile 重跑）")
    existing = {r[1] for r in cur.execute(
        "PRAGMA index_list(grape_t_cloud_sandboxes)").fetchall()}
    missing = [name for name in INDEX_NAMES if name not in existing]
    if missing:
        raise RuntimeError(
            f"202611240004 post_check 未收敛：grape_t_cloud_sandboxes 缺索引 {missing}"
            "（不盖章，下次启动重试）")
    log.info("202611240004 post_check 通过：grape_t_cloud_sandboxes 表与 3 索引在位")
    return list(INDEX_NAMES)


MIGRATION = {
    "version": "202611240004",
    "name": "ensure-cloud-sandboxes-in-runtime",
    "kind": "safe",
    "fn": ensure_cloud_sandboxes_table,
    "domains": ("runtime",),
    "post_check": _postcheck_cloud_sandboxes,
}
