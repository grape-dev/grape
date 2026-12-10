"""takeover_sessions 租约 + 运行代际三列（迁移 202611260013）。

Issue #4361：接管（takeover）会话引入租约与代际围栏：
- ``lease_expires_at``：租约到期（epoch 秒），progress/status/renew/attach 滚动续租，
  上限 = ``token_expires_at``；过期由 sweeper 回收并重派当前节点；
- ``last_heartbeat_at``：最近一次心跳（epoch 秒），仅观测；
- ``generation``：同一事件的运行代际（会话创建时同 event_seq 的 MAX+1），
  旧代 finish/progress 返回 409 ``stale_run``，不覆盖事件。

归属：``takeover_sessions`` 归 runtime（configs/table_ownership.json），补列 SQL 住
本域 migrations 下（跨域守卫 P0-2）；注册由 ``src/api/db_setup.py`` 引导器做
（``register_migration``）。新装库由 ``src/domains/runtime/schema_ddl.py``
``_TAKEOVER_SESSIONS_DDL`` 直接带列，本迁移只服务存量库。

存量兼容：三列默认 0。``generation=0`` 的存量会话不做代际围栏（渐进收紧）；
active 存量会话的租约回填为其 token 到期时间，避免一升级就被 sweeper 当过期回收
（后续心跳会正常刷新租约）。

失败语义：补列失败抛出（不盖章、下次启动重试）；post_check 断言三列在位才盖章。
幂等：``_ensure_column`` 先探测再 ALTER，可重复执行。
"""
from __future__ import annotations

TABLE = "takeover_sessions"
COLUMNS = (
    ("lease_expires_at", "INTEGER NOT NULL DEFAULT 0"),
    ("last_heartbeat_at", "INTEGER NOT NULL DEFAULT 0"),
    ("generation", "INTEGER NOT NULL DEFAULT 0"),
)


def _columns(conn) -> set[str]:
    """后端无关的列名读取（SQLite PRAGMA / MySQL information_schema）。"""
    from src.api import db_setup as ds

    c = conn.cursor()
    if ds._mysql_backend():
        c.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name=%s",
            (TABLE,),
        )
        return {r[0] for r in c.fetchall()}
    return {r[1] for r in c.execute(f"PRAGMA table_info({TABLE})").fetchall()}


def add_takeover_lease_columns(conn=None) -> None:
    """幂等补三列，并回填 active 存量会话的租约（不回填 generation，保持不围栏）。

    连接：``takeover_sessions`` 归 runtime（configs/table_ownership.json），注册式迁移统一
    由 mgmt 进程执行 → 必须取 runtime owner 连接（``_migration_conn("runtime")``），并
    ``force=True`` 绕过「别家域」DDL 守卫；否则 mgmt 库补列失败/被跳过，runtime 存量库
    永远缺列（QA 复审硬违规 #1，对标 ``_fn_create_webhook_inbox_table`` #3580 修法）。
    """
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = ds._migration_conn("runtime", default=db)
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, force=True)
        # 存量 active 会话：租约回填为 token 到期时间（>0 才回填，0 表示无 token 上限，
        # 由 sweeper 的 lease_expires_at>0 过滤跳过，保持懒清理口径）。
        try:
            c.execute(
                f"UPDATE {TABLE} SET lease_expires_at=token_expires_at "
                "WHERE status='active' AND COALESCE(lease_expires_at,0)=0 "
                "AND COALESCE(token_expires_at,0)>0"
            )
        except Exception:  # noqa: BLE001 - 回填失败不阻断补列（下次启动重试）
            pass
        conn.commit()


def verify_takeover_lease_columns(conn=None) -> None:
    """后置校验：三列在位才盖章（同样校验 runtime owner 库）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = ds._migration_conn("runtime", default=db)
    cols = _columns(conn)
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202611260013 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202611260013 post_check 通过：{TABLE} 租约/代际三列在位")


MIGRATION = {
    "version": "202611260013",
    "name": "takeover-lease-generation-columns",
    "kind": "safe",
    "fn": add_takeover_lease_columns,
    "domains": ("runtime",),
    "post_check": verify_takeover_lease_columns,
}
