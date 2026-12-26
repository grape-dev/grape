from __future__ import annotations

_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_sandbox_lifecycle_events (
    id TEXT PRIMARY KEY,
    sandbox_id VARCHAR(255) NOT NULL,  -- uid-guard: allow sandbox handle returned by the platform SDK (external string, not a local PK)
    provider_uid VARCHAR(36) DEFAULT '',
    event_type VARCHAR(32) NOT NULL,
    task_id VARCHAR(255) DEFAULT '',
    event_seq VARCHAR(64) DEFAULT '',
    detail TEXT DEFAULT '',
    created_at TEXT
)
"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_sandbox_lifecycle_sandbox "
    "ON grape_t_sandbox_lifecycle_events(sandbox_id)",
    "CREATE INDEX IF NOT EXISTS idx_sandbox_lifecycle_task "
    "ON grape_t_sandbox_lifecycle_events(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_sandbox_lifecycle_type "
    "ON grape_t_sandbox_lifecycle_events(event_type)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_sandbox_lifecycle_key "
    "ON grape_t_sandbox_lifecycle_events(sandbox_id, event_type)",
)

UNIQUE_INDEX_NAME = "uq_sandbox_lifecycle_key"

INDEX_NAMES = (
    "idx_sandbox_lifecycle_sandbox",
    "idx_sandbox_lifecycle_task",
    "idx_sandbox_lifecycle_type",
    "uq_sandbox_lifecycle_key",
)


def _drop_duplicate_events(c) -> int:
    groups = c.execute(
        "SELECT sandbox_id, event_type FROM grape_t_sandbox_lifecycle_events "
        "GROUP BY sandbox_id, event_type HAVING COUNT(*) > 1").fetchall()
    removed = 0
    for sid, etype in groups:
        keep = c.execute(
            "SELECT id FROM grape_t_sandbox_lifecycle_events "
            "WHERE sandbox_id=? AND event_type=? ORDER BY created_at, id LIMIT 1",
            (sid, etype)).fetchone()
        if not keep:
            continue
        c.execute(
            "DELETE FROM grape_t_sandbox_lifecycle_events "
            "WHERE sandbox_id=? AND event_type=? AND id<>?", (sid, etype, keep[0]))
        removed += c.rowcount or 0
    return removed


def ensure_sandbox_lifecycle_events_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("runtime")

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip("grape_t_sandbox_lifecycle_events"):
            log.info("[DDL_SKIP] `grape_t_sandbox_lifecycle_events`: 归属 runtime，非本域跳过建表")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

    with db_lock:
        c = db.cursor()
        c.execute(_DDL)
        try:
            _meta = {r[1]: int(r[2]) for r in c.execute(
                "PRAGMA index_list(grape_t_sandbox_lifecycle_events)")}
        except Exception:
            _meta = {}
        if _meta.get(UNIQUE_INDEX_NAME) == 0:
            from src.kernel.db_health import is_sqlite_conn
            c.execute(f"DROP INDEX {UNIQUE_INDEX_NAME}" if is_sqlite_conn(db)
                      else f"DROP INDEX {UNIQUE_INDEX_NAME} ON grape_t_sandbox_lifecycle_events")
            log.warning(
                f"202612090003 同名非唯一索引 {UNIQUE_INDEX_NAME} 已 DROP，按唯一约束重建")
            _meta.pop(UNIQUE_INDEX_NAME, None)
        if UNIQUE_INDEX_NAME not in _meta:
            _dupes = _drop_duplicate_events(c)
            if _dupes:
                log.warning(f"202612090003 清理重复生命周期事件 {_dupes} 行（唯一约束前置）")
        for idx in _INDEXES:
            try:
                c.execute(idx)
            except Exception as exc:
                log.warning(f"202612090003 建索引跳过: {exc}")
        db.commit()
    log.info("202612090003 grape_t_sandbox_lifecycle_events 已就位")


def _postcheck_sandbox_lifecycle_events(conn=None) -> list:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    if conn is None:
        conn, _ = db_pair("runtime")
    cur = conn.cursor()
    rows = cur.execute("PRAGMA table_info(grape_t_sandbox_lifecycle_events)").fetchall()
    if not rows:
        raise RuntimeError(
            "202612090003 post_check 未收敛：grape_t_sandbox_lifecycle_events 表不存在"
            "（不盖章，下次启动重试；撞号时进 reconcile 重跑）")
    _idx = {r[1]: r for r in cur.execute(
        "PRAGMA index_list(grape_t_sandbox_lifecycle_events)").fetchall()}
    existing = set(_idx)
    missing = [name for name in INDEX_NAMES if name not in existing]
    if missing:
        raise RuntimeError(
            f"202612090003 post_check 未收敛：grape_t_sandbox_lifecycle_events 缺索引 {missing}"
            "（不盖章，下次启动重试）")
    _uq = _idx.get(UNIQUE_INDEX_NAME)
    if _uq is not None and not int(_uq[2]):
        raise RuntimeError(
            f"202612090003 post_check 未收敛：{UNIQUE_INDEX_NAME} 存在但不是唯一索引"
            "（不盖章，下次启动重试）")
    log.info(
        f"202612090003 post_check 通过：grape_t_sandbox_lifecycle_events 表与 "
        f"{len(INDEX_NAMES)} 索引在位")
    return list(INDEX_NAMES)


MIGRATION = {
    "version": "202612090003",
    "name": "sandbox-lifecycle-events-table",
    "kind": "safe",
    "fn": ensure_sandbox_lifecycle_events_table,
    "domains": ("runtime",),
    "post_check": _postcheck_sandbox_lifecycle_events,
}
