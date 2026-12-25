from __future__ import annotations

INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_patrol_findings_task_kind "
    "ON grape_t_patrol_findings(task_id, kind)",
    "CREATE INDEX IF NOT EXISTS idx_patrol_findings_status_updated "
    "ON grape_t_patrol_findings(status, updated_at)",
)


def ensure_patrol_findings_indexes() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip("grape_t_patrol_findings"):
            log.info("[DDL_SKIP] `grape_t_patrol_findings`: 归属 mgmt，非本域跳过建索引")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    with db_lock:
        c = db.cursor()
        for idx in INDEXES:
            c.execute(idx)
        db.commit()
    log.info("202611231002 巡检 findings 查询索引已在 owner 域（mgmt）就位: "
             "[idx_patrol_findings_task_kind, idx_patrol_findings_status_updated]")


def verify_patrol_findings_indexes() -> None:
    from src.kernel.session_manager import db as conn

    cur = conn.cursor()
    rows = cur.execute("PRAGMA index_list(grape_t_patrol_findings)").fetchall() or []
    names = {r[1] for r in rows}
    for idx in ("idx_patrol_findings_task_kind", "idx_patrol_findings_status_updated"):
        if idx not in names:
            raise RuntimeError(
                f"索引 {idx} 未在 grape_t_patrol_findings 上建立"
                f"（后置校验失败；不盖章，下次启动重试）")


MIGRATION = {
    "version": "202611231002",
    "name": "patrol-findings-scan-indexes",
    "kind": "safe",
    "fn": ensure_patrol_findings_indexes,
    "domains": ("mgmt",),
}
