"""Issue #4588 复审：user_feedback 客户端上下文三列的查询索引（mgmt 域，迁移 202611270006）。

背景：202611270005 只补了三列（client_channel / plugin_version / client_os），而
`GET /api/feedback/list` 的 channel/os/plugin_version 过滤与 `GET /api/feedback/stats`
的三个分组都直接落在这三列上。没有索引时每条列表/统计请求都是全表扫描，反馈量上来后
管理页会明显变慢（list 每页还会顺带跑 5 条聚合）。

索引列选择：
  idx_user_feedback_client_channel(client_channel)
  idx_user_feedback_client_os(client_os)
  idx_user_feedback_plugin_version(plugin_version)
    三列各自等值筛选 + GROUP BY，单列索引即可；channel/os 有写入白名单（基数 ≤4），
    plugin_version 是自由文本但长度 ≤64，单列索引足够承担等值匹配与分组。
  不建复合索引：过滤条件可任意组合（channel/os/plugin_version × status/source），
  单列索引让优化器按组合挑选，避免为每种组合维护复合索引。

幂等：`CREATE INDEX IF NOT EXISTS`（MySQL 由 kernel.mysql_compat 翻译），重跑零写入；
后置校验用 `PRAGMA index_list`（同样经兼容层翻译）——任一索引不在位就抛错不盖章。

归属：user_feedback 归 mgmt（configs/table_ownership.json）；非本域进程跳过建索引
（由 mgmt 域收敛），与 patrol_findings_indexes 同口径。
"""
from __future__ import annotations

TABLE = "user_feedback"

INDEXES = (
    ("idx_user_feedback_client_channel",
     "CREATE INDEX IF NOT EXISTS idx_user_feedback_client_channel "
     "ON user_feedback(client_channel)"),
    ("idx_user_feedback_client_os",
     "CREATE INDEX IF NOT EXISTS idx_user_feedback_client_os "
     "ON user_feedback(client_os)"),
    ("idx_user_feedback_plugin_version",
     "CREATE INDEX IF NOT EXISTS idx_user_feedback_plugin_version "
     "ON user_feedback(plugin_version)"),
)


def ensure_feedback_client_context_indexes() -> None:
    """为 user_feedback 三列建查询索引；幂等，失败抛出（不盖章）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(TABLE):
            log.info(f"[DDL_SKIP] `{TABLE}`: 归属 mgmt，非本域跳过建索引")
            return
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    with db_lock:
        c = db.cursor()
        for _name, ddl in INDEXES:
            c.execute(ddl)
        db.commit()
    log.info("202611270006 反馈客户端上下文索引已在 owner 域（mgmt）就位: "
             f"{[name for name, _ in INDEXES]}")


def verify_feedback_client_context_indexes() -> None:
    """后置校验：三条索引均在位；缺则 raise 不盖章（下次启动重试）。"""
    from src.kernel.session_manager import db as conn

    cur = conn.cursor()
    rows = cur.execute(f"PRAGMA index_list({TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    missing = [name for name, _ in INDEXES if name not in names]
    if missing:
        raise RuntimeError(
            f"202611270006 post_check 未收敛：{TABLE} 缺索引 {missing}"
            f"（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202611270006",
    "name": "issue4588-user-feedback-client-context-indexes",
    "kind": "safe",
    "fn": ensure_feedback_client_context_indexes,
    "domains": ("mgmt",),
    "post_check": verify_feedback_client_context_indexes,
}