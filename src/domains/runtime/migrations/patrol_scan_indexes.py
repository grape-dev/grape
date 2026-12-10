from __future__ import annotations

INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_events_type_status_seq "
    "ON events(event_type, status, seq)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_status_completed_id "
    "ON agent_tasks(status, completed_at, id)",
)


def ensure_patrol_scan_indexes() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        for tbl in ("events", "agent_tasks"):
            if _own.should_skip(tbl):
                log.info(f"[DDL_SKIP] `{tbl}`: 归属 runtime，非本域跳过建索引")
                return
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    with db_lock:
        c = db.cursor()
        for idx in INDEXES:
            c.execute(idx)
        db.commit()
    log.info("202611231001 巡检候选复合索引已在 owner 域（runtime）就位: "
             "[idx_events_type_status_seq, idx_tasks_status_completed_id]")


def verify_patrol_scan_indexes() -> None:
    from src.kernel.session_manager import db as conn

    cur = conn.cursor()
    for tbl, idx in (
        ("events", "idx_events_type_status_seq"),
        ("agent_tasks", "idx_tasks_status_completed_id"),
    ):
        rows = cur.execute(f"PRAGMA index_list({tbl})").fetchall() or []
        names = {r[1] for r in rows}
        if idx not in names:
            raise RuntimeError(
                f"索引 {idx} 未在 {tbl} 上建立（后置校验失败；不盖章，下次启动重试）")


MIGRATION = {
    "version": "202611231001",
    "name": "patrol-scan-composite-indexes",
    "kind": "safe",
    "fn": ensure_patrol_scan_indexes,
    "domains": ("runtime",),
}
