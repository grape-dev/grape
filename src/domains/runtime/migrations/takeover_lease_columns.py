from __future__ import annotations

TABLE = "takeover_sessions"
COLUMNS = (
    ("lease_expires_at", "INTEGER NOT NULL DEFAULT 0"),
    ("last_heartbeat_at", "INTEGER NOT NULL DEFAULT 0"),
    ("generation", "INTEGER NOT NULL DEFAULT 0"),
)


def _columns(conn) -> set[str]:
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
