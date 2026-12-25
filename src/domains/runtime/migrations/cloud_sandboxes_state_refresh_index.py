from __future__ import annotations

INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_cloud_sandboxes_state_refresh "
    "ON grape_t_cloud_sandboxes(state, last_refresh_at)",
)

INDEX_NAMES = ("idx_cloud_sandboxes_state_refresh",)


def ensure_cloud_sandboxes_state_refresh_index() -> None:
    from src.kernel.config import log

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip("grape_t_cloud_sandboxes"):
            log.info("[DDL_SKIP] `grape_t_cloud_sandboxes`: 归属 runtime，非本域跳过建索引")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        for idx in INDEXES:
            c.execute(idx)
        db.commit()
    log.info("202612160003 沙箱终态扫描复合索引已在 owner 域（runtime）就位: "
             "idx_cloud_sandboxes_state_refresh(state, last_refresh_at)")


def verify_cloud_sandboxes_state_refresh_index() -> None:
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    cur = db.cursor()
    rows = cur.execute("PRAGMA index_list(grape_t_cloud_sandboxes)").fetchall() or []
    names = {r[1] for r in rows}
    missing = [name for name in INDEX_NAMES if name not in names]
    if missing:
        raise RuntimeError(
            f"202612160003 post_check 未收敛：grape_t_cloud_sandboxes 缺索引 {missing}"
            "（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612160003",
    "name": "issue4809-cloud-sandboxes-state-refresh-index",
    "kind": "safe",
    "fn": ensure_cloud_sandboxes_state_refresh_index,
    "domains": ("runtime",),
    "post_check": verify_cloud_sandboxes_state_refresh_index,
}
