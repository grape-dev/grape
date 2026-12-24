from __future__ import annotations

from src.domains.insight.track import ddl as _ddl

TABLES = (
    (_ddl.TABLE_DIM_REPO, _ddl._OBS_TRACK_DIM_REPO_DDL),
    (_ddl.TABLE_DIM_NODE, _ddl._OBS_TRACK_DIM_NODE_DDL),
    (_ddl.TABLE_CATALOG, _ddl._OBS_TRACK_EVENT_CATALOG_DDL),
    (_ddl.TABLE_EVENT, _ddl._OBS_TRACK_EVENT_DDL),
    (_ddl.TABLE_UV_DAY, _ddl._OBS_TRACK_UV_DAY_DDL),
    (_ddl.TABLE_ROLLUP, _ddl._OBS_TRACK_ROLLUP_DDL),
    (_ddl.TABLE_REJECT, _ddl._OBS_TRACK_INGEST_REJECT_DDL),
    (_ddl.TABLE_AUDIT, _ddl._OBS_TRACK_AUDIT_DDL),
)

INDEXES = (
    ("ix_grape_t_obs_track_event_day_name", _ddl._OBS_TRACK_EVENT_DAY_IDX_DDL),
    ("ix_grape_t_obs_track_event_day_page", _ddl._OBS_TRACK_EVENT_PAGE_IDX_DDL),
    ("ix_grape_t_obs_track_audit_created", _ddl._OBS_TRACK_AUDIT_IDX_DDL),
)

EXPECTED = tuple(name for name, _ in TABLES)


def _table_present(c, name: str) -> bool:
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "mysql":
        c.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = %s",
            (name,),
        )
        row = c.fetchone()
        return bool(row and int(row[0] or 0) > 0)
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return c.fetchone() is not None


def ensure_track_tables() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own

        def _skip(name: str) -> bool:
            return _own.should_skip(name)
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

        def _skip(name: str) -> bool:
            return False

    with db_lock:
        c = db.cursor()
        built = 0
        for name, ddl in TABLES:
            if _skip(name):
                log.info(f"[DDL_SKIP] `{name}`: 非本域归属，跳过建表")
                continue
            c.execute(ddl)
            built += 1
        for name, ddl in INDEXES:
            c.execute(ddl)
        db.commit()
    log.info(f"202611300010 埋点表就绪：建表 {built} 张 + 索引 {len(INDEXES)} 个")


def verify_track_tables() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    missing = []
    with db_lock:
        c = db.cursor()
        for name in EXPECTED:
            if not _table_present(c, name):
                missing.append(name)
    if missing:
        raise RuntimeError(
            f"202611300010 post_check 未收敛：缺表 {', '.join(missing)}（不盖章，下次启动重试）"
        )
    log.info(f"202611300010 post_check 通过：{len(EXPECTED)} 张埋点表在位")
