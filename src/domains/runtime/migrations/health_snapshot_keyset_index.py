"""agent_tasks 健康分快照键集分页索引（Issue #6818，登记式迁移 202612130002）。

`_snapshot_task_rows` 按 (completed_at DESC, id DESC) 键集翻页取窗口内终态行，
索引列序 (runtime_id, completed_at, id) 与等值列 + 排序游标列一致，避免每页对窗口行
做全序重扫与排序。幂等：IF NOT EXISTS，post_check 断言索引在位才盖章。
"""
from __future__ import annotations

INDEX_NAME = "idx_agent_tasks_runtime_completed_id"
TABLE = "agent_tasks"
MIGRATION_VERSION = "202612130002"
MIGRATION_NAME = "issue6818-agent-tasks-runtime-completed-id-index"
CREATE_SQL = (
    f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
    f"ON {TABLE}(runtime_id, completed_at, id)"
)


def ensure_health_snapshot_keyset_index() -> None:
    """在 owner 域（runtime）库建健康分快照键集分页索引；幂等。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(TABLE):
            log.info(f"[DDL_SKIP] `{TABLE}`: 归属 runtime，非本域跳过建索引")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    with db_lock:
        c = db.cursor()
        c.execute(CREATE_SQL)
        db.commit()
    log.info(f"{MIGRATION_VERSION} 健康分快照键集分页索引已就位: [{INDEX_NAME}]")


def verify_health_snapshot_keyset_index() -> None:
    """后置校验：索引必须真的在位；缺则 raise 不盖章。"""
    from src.kernel.session_manager import db as conn

    cur = conn.cursor()
    rows = cur.execute(f"PRAGMA index_list({TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    if INDEX_NAME not in names:
        raise RuntimeError(
            f"索引 {INDEX_NAME} 未在 {TABLE} 上建立（后置校验失败；不盖章，下次启动重试）")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": ensure_health_snapshot_keyset_index,
    "domains": ("runtime",),
    "post_check": verify_health_snapshot_keyset_index,
}