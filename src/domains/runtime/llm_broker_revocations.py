"""LLM broker 任务失效名单（阶段 3 c 方案 C3）。

吊销权威从「票行存在性」（grape_t_task_proxy_tokens 行被 purge 即 revoked）
换成「失效名单行存在」——票行停写停读（C4）后行存在性判据物理失效，名单是
唯一可判面。表归 runtime 域：唯一的判读方（ctrl_resolve，跑在 worker）和
唯一的写方（吊销动作经 runtime 侧 TokenManager.revoke）都在 runtime 侧。

读序（ctrl_resolve / embedded verify 共用）：
    名单表有行 → revoked；
    名单表缺行 → alive（票行 COUNT 回落链只在「名单表尚未盖章」的升级瞬间
    存在，见 llm_broker_control 的调用点——名单表存在后不再回查票行）。
"""

from __future__ import annotations

import os
import threading

from src.kernel import db_registry
from src.kernel.config import log

# SQL 方言约定：本模块语句全部按仓规写 SQLite 方言（`?` 占位 + `datetime('now')`），
# `db_registry` 的兼容游标经 mysql_compat.translate_sql 翻译到 MySQL。写成 `%s`
# 会在单库/SQLite 拓扑下直接 `near "%"` 报错（架构守护 B1 实测形态）。
TABLE = "grape_t_llm_broker_revocations"
_ROW_ID = "llm-broker-revocations"

# 迁移注册号（db_setup 登记 + post_check 报错共用，杜绝两处手抄漂移）
MIGRATION_VERSION = "202612160012"

DDL = (
    "CREATE TABLE IF NOT EXISTS " + TABLE + " ("
    "id TEXT PRIMARY KEY, "
    "task_id TEXT NOT NULL, "
    "revoked_at TEXT NOT NULL DEFAULT (datetime('now'))"
    ")"
)

_lock = threading.Lock()


def _pair():
    """runtime 域 owner 连接（同 llm_broker_settings 的口径：三库走域 DSN、
    单库回落进程主库，方言由兼容代理翻译——SQL 全部写 SQLite 方言）。"""
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def ensure_table(conn=None) -> bool:
    """建表（幂等）。单行种子不需要——名单语义是「有行=失效」，空表=全部有效。

    无 conn 时走 `_pair()`——直调 `domain_db()` 在无 DSN 拓扑返回 None，
    建表自身先炸（架构守护 B1 同族修复）。
    """
    if conn is not None:
        c = conn.cursor()
        c.execute(DDL)
        conn.commit()
        return True
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(DDL)
        conn.commit()
    return True


def verify_table(conn=None) -> None:
    if conn is not None:
        _check_table(conn.cursor())
        return
    conn, lock = _pair()
    with lock:
        _check_table(conn.cursor())


def ensure_table_migration() -> bool:
    """迁移入口（db_setup 注册的 fn）：mgmt 进程统一执行迁移，取连接用
    `_migration_conn`（域有独立 DSN 切 owner 库，单库回落进程库）——与同域
    release_guard_cross_repo_columns 同款口径。"""
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    # owner 域连接也必须持锁（进程内单例连接的互斥使用——按域锁持有，
    # 不按「conn 是不是进程主库」判定，否则域连接侧无锁并发 commit）
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        c = conn.cursor()
        c.execute(DDL)
        conn.commit()
    return True


def verify_table_migration() -> None:
    """迁移 post_check（与 ensure_table_migration 同连接口径）。"""
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        _check_table(conn.cursor())


def _check_table(c) -> None:
    c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"{MIGRATION_VERSION} post_check 未收敛："
                           f"{TABLE} 缺表（不盖章，下次启动重试）")


def revoke_task(task_id: str) -> None:
    """写失效名单（幂等：REPLACE 同主键不翻倍）。失败 raise——调用方须知道
    吊销未生效（与旧 purge 路径的 raise 语义一致）。

    revoked_at 显式传 UTC 值（gmtime），不依赖 DDL DEFAULT datetime('now')——
    那条在 MySQL 侧翻译为服务器本地 NOW()，非 UTC 主机写入/清理两侧口径
    各偏一个时区。写入侧与 purge cutoff 同为 UTC 后，保留窗口与部署时区
    解耦；DDL DEFAULT 仅为缺列兜底保留。"""
    if not task_id:
        raise ValueError("revoke requires task_id")
    import time as _time
    _utc_now = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime())
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"REPLACE INTO {TABLE} (id, task_id, revoked_at) "
            f"VALUES (?, ?, ?)",
            (_ROW_ID + ":" + task_id, task_id, _utc_now))
        conn.commit()
    log.info(f"llm-broker revocation recorded task={task_id}")
    # 审计留痕（C3）：谁在何时吊销了哪个任务——落 insight 审计面（失败只告警，
    # 不反压吊销动作本身）。node_id 记 server=控制面路径。
    try:
        from src.domains.insight.observability.broker_ctrl_audit import safe_record
        safe_record(task_id=task_id, result="revoked_write", node_id="server",
                    ticket_fp="", key_fp="", remote_ip="", http_status=0)
    except Exception as _ae:  # pragma: no cover
        log.warning(f"llm-broker revocation audit write failed: {_ae}")


def is_revoked(task_id: str) -> bool:
    """判失效（读点在热路径上——ctrl_resolve 每次拉取判一次）。

    按主键 id 查（写侧同键 `llm-broker-revocations:<task_id>`）：
    task_id 无索引，按列查在名单增长后退化为全表扫；主键查恒走索引。
    """
    if not task_id:
        return False
    try:
        conn, lock = _pair()
        with lock:
            c = conn.cursor()
            c.execute(f"SELECT 1 FROM {TABLE} WHERE id=? LIMIT 1",
                      (_ROW_ID + ":" + task_id,))
            return bool(c.fetchone())
    except Exception as e:
        # 判读失败不能默认「有效」（吊销旁路）也不能默认「失效」（全库误杀）——
        # raise 交调用方按其失败语义处置（ctrl_resolve 记 miss+502）
        raise RuntimeError(f"revocation lookup failed: {e}")


def clear_task(task_id: str) -> None:
    """从名单清除（恢复任务签票资格）。幂等。"""
    if not task_id:
        return
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"DELETE FROM {TABLE} WHERE id=?", (_ROW_ID + ":" + task_id,))
        conn.commit()


# 保留期（A7）：名单是「有行=失效」判据，行龄超过票据最长生命周期（65min TTL）
# 后对判读无影响——超期行清理防单调膨胀。调用点：obs_rollup 日巡检。
KEEP_DAYS = int(os.environ.get("GRAPE_LLM_BROKER_REVOCATIONS_KEEP_DAYS", "7") or 7)
# ↑ 来源 <undecided: 需审计/合规对吊销追溯窗口的要求>——65min 是安全下界，7 为
#   排障回看余量占位；定值后在此登记五源。


def purge_old_rows(keep_days: int = KEEP_DAYS, batch: int = 5000) -> int:
    """删掉超期名单行（revoked_at 升序分批）。返回删除数；失败抛给巡检吞掉。

    batch 5000 <undecided: 需单批 DELETE 锁持有时长与 p95 实测>——批大小直接
    决定 verify 热路径可被阻塞的最长时长（锁按批持有），实测前为占位整数。
    """
    import time as _time
    conn, lock = _pair()
    # revoked_at 由写入侧（revoke_task）以应用层 UTC 串显式传参（空格分隔），
    # DDL DEFAULT 仅为缺列兜底保留；比较只依赖「与 cutoff 同格式同区、字典序
    # 可比」。cutoff 同样在应用层用 gmtime（UTC）预计算——两侧同源同口径。
    # 锁按批持有：整轮持锁会让大积压库首次巡检期间阻塞 is_revoked/revoke_task
    # （LLM 转发 verify 路径排队）。
    # 判定 SQL 走纯 `?` 参数：带修饰符的 datetime('now',?) 变体是 SQLite 私有
    # 方言，mysql_compat 不翻译（MySQL 1064 被巡检 except 吞掉后清理恒失败）。
    cut = _time.strftime("%Y-%m-%d %H:%M:%S",
                         _time.gmtime(_time.time() - keep_days * 86400))
    deleted = 0
    while True:
        with lock:
            c = conn.cursor()
            c.execute(
                f"SELECT id FROM {TABLE} WHERE revoked_at != '' "
                f"AND revoked_at < ? ORDER BY revoked_at, id LIMIT ?",
                (cut, int(batch)))
            rows = c.fetchall()
            if rows:
                c.executemany(f"DELETE FROM {TABLE} WHERE id = ?", [(r[0],) for r in rows])
                conn.commit()
        if not rows:
            break
        deleted += len(rows)
    if deleted:
        log.info(f"llm-broker revocations purged rows={deleted} keep_days={keep_days}")
    return deleted


# 注册登记（db_setup 用 register_migration(**MIGRATION) 展开注册）：版本号单一来源
# 在本模块的 MIGRATION_VERSION，api 层引导器只做接线。
MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": "llm-broker-revocations-table",
    "kind": "safe",
    "domains": ("runtime",),
    "fn": ensure_table_migration,
    "post_check": verify_table_migration,
}

