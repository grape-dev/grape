"""分布式锁表（迁移 202612250003，Issue #6380）。

Version note: renumbered from 202612080001 to 202612250003 because origin/dev
already stamped 202612080001 to the repo-host-failures migration (same collision
pattern as attachments_json_column -> 202612240004).

``distributed_locks`` 只在 ``_NEW_TABLES`` 里登记过，而 ``_create_tables()`` 只在新装库
首跑；已盖 legacy-stamp 的存量库启动不跑它，早期建的 worker 库因此永远缺这张表。
缺表时 ``branch_guard`` 的租约抢锁抛 ``no such table``，守卫按 fail-open 静默放行，
租约/漂移校验失效。

本迁移用同一份 DDL（``CREATE TABLE IF NOT EXISTS``）注册进 runtime 域，存量库每次
启动幂等补建（表已存在零写入）。表归 runtime 域（``configs/table_ownership.json``），
连接走 ``db_pair("runtime")``：三库拓扑落 runtime 库，单库/测试落进程库。失败抛出不
盖章、下次启动重试。``post_check`` 断言关系在位才盖章。
"""
from __future__ import annotations

_TABLE = "distributed_locks"


def _ensure_distributed_locks_table() -> None:
    from src.domains.runtime.schema_ddl import _DISTRIBUTED_LOCKS_DDL
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DISTRIBUTED_LOCKS_DDL)
        db.commit()
    log.info(f"202612250003: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _verify_distributed_locks_table() -> None:
    from src.domains.runtime.schema_probe import relation_kind
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        kind = relation_kind(db.cursor(), _TABLE)
    if kind is None:
        raise RuntimeError(f"202612250003 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    log.info(f"202612250003 post_check 通过：{_TABLE} 在位 ({kind})")


MIGRATION = {
    "version": "202612250003",
    "name": "ensure-distributed-locks-table",
    "kind": "safe",
    "fn": _ensure_distributed_locks_table,
    "domains": ("runtime",),
    "post_check": _verify_distributed_locks_table,
}
