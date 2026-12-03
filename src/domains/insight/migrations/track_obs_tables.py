"""建 insight 埋点域 8 张表（迁移 202611300010，埋点收数 grape-track）。

背景：埋点收数（`src/domains/insight/track/`）的 DDL 原先只登记在
`src/api/db_setup.py::_NEW_TABLES`，而 `_NEW_TABLES` 只在新装库首跑；insight 是
既有库（各环境的 insight 库），因此运行期 `grape_t_obs_track_event` 不存在，
后台写线程报 `(1146, "Table '<db>.grape_t_obs_track_event' doesn't exist")`，
health 里 `failed` 持续增长而 `written` 恒为 0。

归属：8 张表全部归 insight 域（写路径 `src/domains/insight/track/store.py` 同域读写），
故 `domains=("insight",)`——只有 insight 角色的进程会跑这条。
`configs/table_ownership.json` 里已把这 8 张表登记为 insight 归属。

命名口径：架构守护 3.0 A6/A12 —— 表名 `grape_t_obs_track_*`，主键为应用侧 UUID4
（`VARCHAR(36)`）。旧名 `obs_track_*`（整数自增主键）由迁移 202611300013 搬行后删除。

版本号 202611300010：取号前核对过源内已登记号的最大值为 202611280003，
insight 库 `grape_t_schema_migrations` 现值为 202611260009，本号在源内与该库均未占用
（同号异名会被台账判「已执行」而永久跳过，DDL 永不执行，见 #3759 取号口径）。

幂等：`CREATE TABLE IF NOT EXISTS` + `CREATE INDEX IF NOT EXISTS`（MySQL 侧由
`src/kernel/mysql_compat.py` 翻译成带存在性检查的 DDL），存量库重跑零写入；
新装库口径仍由 `db_setup._NEW_TABLES` 保证（两侧引用同一批 DDL 常量，不各写一份）。
"""
from __future__ import annotations

from src.domains.insight.track import ddl as _ddl

#: 表名 → 建表 DDL（顺序即建表顺序：维度/目录表在前，事实表在后，便于人工排查）。
#: 审计表与业务表同批建：INDEXES 里有 `ix_grape_t_obs_track_audit_created`，
#: 建表清单缺它会让存量库首跑在 CREATE INDEX 处报 1146（不盖章、013 也不执行）。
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

#: 索引：建表之后追加（依赖事实表存在）。
INDEXES = (
    ("ix_grape_t_obs_track_event_day_name", _ddl._OBS_TRACK_EVENT_DAY_IDX_DDL),
    ("ix_grape_t_obs_track_event_day_page", _ddl._OBS_TRACK_EVENT_PAGE_IDX_DDL),
    # 审计表按 created_at 前缀清理（保留期与事件表一致），没索引会全表扫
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
    """在 owner 域（insight）库建 8 张表 + 3 个索引；幂等。失败抛出（不吞）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own

        def _skip(name: str) -> bool:
            return _own.should_skip(name)
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

        def _skip(name: str) -> bool:  # type: ignore[misc]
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
    """后置校验：8 张表都在位才盖章；缺任意一张则抛错（不盖章，下次启动重试）。"""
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