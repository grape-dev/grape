"""session_api_tokens 显式撤销标记（Issue #6562 / QA O-1）。

背景：`revoke_session_token` 用「把 expires_at 缩短到 now+180s」表达撤销，表上没有
撤销态；`extend_session_token` 对整行只改 expires_at，滑动续期会把被作废的令牌重新
推到 now+TTL —— 撤销退化成建议值。

本迁移补一列（新装库由 `db_setup` 的 session_api_tokens DDL 直接带列，本迁移只服务存量库）：

- ``revoked_at``：撤销时间（epoch 秒），0/NULL = 未撤销。续期只延长未撤销的行
  （`session_token_extend_active`），立即吊销仍走 DELETE（行消失即不可复活）。

归属：session_api_tokens 归 mgmt 域（configs/table_ownership.json），补列 SQL 住本域
migrations 下；注册由 src/api/db_setup.py 引导器做（字面量登记）。失败语义对齐既有迁移：
非 owner 库 → `_NonOwnerObject` 跳过不盖章；属主域守卫命中 → 显式抛错；post_check 探列齐全才盖章。

版本号 202612130001：按 #3759 口径取当日序号 001（20261212 已用 001）。
"""
from __future__ import annotations

TABLE = "session_api_tokens"
COLUMNS = (
    ("revoked_at", "INTEGER NOT NULL DEFAULT 0"),
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），revoked_at 由 mgmt 库补齐")


def add_session_token_revoked_at(conn=None) -> None:
    """幂等补列（存量库首跑/重跑都安全；失败即抛，不盖章）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_session_token_revoked_at(conn=None) -> None:
    """后置校验：列齐全才盖章（缺列/非属主抛错，下次启动重试）。"""
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612130001 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612130001",
    "name": "issue6562-session-token-revoked-at",
    "kind": "safe",
    "fn": add_session_token_revoked_at,
    "domains": ("mgmt",),
    "post_check": verify_session_token_revoked_at,
}