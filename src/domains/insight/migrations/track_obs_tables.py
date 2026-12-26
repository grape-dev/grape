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

VOICE_TABLES = (
    (_ddl.TABLE_VOICE, _ddl._OBS_TRACK_VOICE_DDL),
)
VOICE_INDEXES = (
    ("ix_grape_t_obs_track_voice_received_app", _ddl._OBS_TRACK_VOICE_RECEIVED_APP_IDX_DDL),
    ("ix_grape_t_obs_track_voice_app_install_received",
     _ddl._OBS_TRACK_VOICE_APP_INSTALL_RECEIVED_IDX_DDL),
)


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


def _index_present(c, name: str) -> bool:
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "mysql":
        c.execute(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND index_name = %s",
            (name,),
        )
        row = c.fetchone()
        return bool(row and int(row[0] or 0) > 0)
    c.execute("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (name,))
    return c.fetchone() is not None


def ensure_track_voice_tables() -> None:
    """在 owner 域（insight）库建声音库表 + 2 个索引；幂等。失败抛出（不吞）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own

        def _skip(name: str) -> bool:
            return _own.should_skip(name)
    except Exception as _e:  # noqa: BLE001
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

        def _skip(name: str) -> bool:  # type: ignore[misc]
            return False

    with db_lock:
        c = db.cursor()
        built = 0
        for name, ddl in VOICE_TABLES:
            if _skip(name):
                log.info(f"[DDL_SKIP] `{name}`: 非本域归属，跳过建表")
                continue
            c.execute(ddl)
            built += 1
        for _name, ddl in VOICE_INDEXES:
            c.execute(ddl)
        db.commit()
    log.info(f"202612230009 声音库表就绪：建表 {built} 张 + 索引 {len(VOICE_INDEXES)} 个")


def verify_track_voice_tables() -> None:
    """后置校验：声音库表 + 两个索引在位才盖章；缺任意一项则抛错。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    missing = []
    with db_lock:
        c = db.cursor()
        for name, _ddl in VOICE_TABLES:
            if not _table_present(c, name):
                missing.append(name)
        for name, _ddl in VOICE_INDEXES:
            if not _index_present(c, name):
                missing.append(name)
    if missing:
        raise RuntimeError(
            f"202612230009 post_check 未收敛：缺 {', '.join(missing)}（不盖章，下次启动重试）"
        )
    log.info("202612230009 post_check 通过：声音库表与索引在位")