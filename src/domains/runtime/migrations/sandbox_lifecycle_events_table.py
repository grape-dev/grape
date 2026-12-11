"""沙箱平台侧生命周期事件表（Issue #5432，迁移 202612090003）。

背景：终止归因原先在无任何证据时兜底断言 ``sandbox_evict``，与真实驱逐同形，监控
无法证伪。本表承接 provider 侧生命周期事件（created / evicted / oom_killed /
host_shutdown），以 sandbox_id + provider_id + task_id + event_seq + 时间对齐，
使 ``sandbox_evict`` 只在有平台事件支撑时输出，并支持 sandbox_id → task_id 反查。

表归 runtime（沙箱实例数据是运行域资产），DDL 幂等 IF NOT EXISTS；post_check 兜底
跨分支撞号（进 reconcile 队列重跑）。
"""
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
    # 幂等的库级判据：进程间并发上报同一 (sandbox_id, event_type) 时，进程锁不再互斥，
    # 由唯一约束兜底，重复事件入不了表。
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_sandbox_lifecycle_key "
    "ON grape_t_sandbox_lifecycle_events(sandbox_id, event_type)",
)

#: 幂等去重键的名字：post_check 还要验它是唯一索引，不只看名字在位。
UNIQUE_INDEX_NAME = "uq_sandbox_lifecycle_key"

#: post_check 用：表 + 三索引都在位才算迁移到位（与 _INDEXES 一一对应）。
INDEX_NAMES = (
    "idx_sandbox_lifecycle_sandbox",
    "idx_sandbox_lifecycle_task",
    "idx_sandbox_lifecycle_type",
    "uq_sandbox_lifecycle_key",
)


def _drop_duplicate_events(c) -> int:
    """建唯一索引前清掉存量重复行，保留每个 (sandbox_id, event_type) 的首条。

    老库可能已被并发上报写入重复行；不去重则 CREATE UNIQUE INDEX 失败，迁移永远
    不盖章。返回删除行数。
    """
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
    """在 owner 域（runtime）建表 + 索引；幂等。"""
    from src.kernel.config import log
    # 表归 runtime，迁移可能在非 runtime 进程里被调度；owner 域原语在单库拓扑下
    # 回落进程库，分库拓扑下取 runtime 自有连接（进程库写别域表会静默落错库）。
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("runtime")

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip("grape_t_sandbox_lifecycle_events"):
            log.info("[DDL_SKIP] `grape_t_sandbox_lifecycle_events`: 归属 runtime，非本域跳过建表")
            return
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

    # 索引在位即已升级过：重复行不可能再生，清理只在首次升级/索引缺失时跑，不随每次
    # 启动重放。索引元数据在写锁内读：DDL 与判据必须看同一时刻的状态。
    with db_lock:
        c = db.cursor()
        c.execute(_DDL)
        # 同名非唯一索引不会因 `CREATE UNIQUE INDEX IF NOT EXISTS` 被替换（兼容层见同名
        # 索引在位即跳过），唯一约束会一直缺着、post_check 每次启动都不盖章——显式 DROP
        # 后走下面的建索引语句重建。已唯一或无同名索引时零改动。
        try:
            _meta = {r[1]: int(r[2]) for r in c.execute(
                "PRAGMA index_list(grape_t_sandbox_lifecycle_events)")}
        except Exception:  # noqa: BLE001 - 元数据不可得：按无索引处理，交给建索引语句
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
            except Exception as exc:  # noqa: BLE001 - 索引名冲突等不影响建表
                log.warning(f"202612090003 建索引跳过: {exc}")
        db.commit()
    log.info("202612090003 grape_t_sandbox_lifecycle_events 已就位")


def _postcheck_sandbox_lifecycle_events(conn=None) -> list:
    """后置校验：表与三索引都在位才盖章；否则 raise（不盖章，下次重试）。"""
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
    # 名字在位不等于约束在位：唯一键是去重的唯一兜底，缺了会让并发上报重新插重复行。
    # PRAGMA index_list 的 unique 列（第 3 列）=1 才代表唯一索引，按实际属性判而不是按名字。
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
