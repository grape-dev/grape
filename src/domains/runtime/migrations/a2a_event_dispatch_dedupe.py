"""A2A 事件派发幂等台账（迁移 202612210005，Issue #7179）。

同一 ``(repo, pr, head_sha)`` 的 a2a 复审会以不同源 seq 并发到达：事件创建是
两行、派发是两路副本。去重键落在派发层台账，绑定实际派发事件 seq；无 head
锚点的事件（issue 级）回落到事件 seq 键，保证同一事件重派仍被折叠。

台账只记录派发权归属，事件本身仍是幂等键的持久查询源（payload 带
``_a2a_dispatch_key``）：并发副本可先按键读台账、再按 seq 读事件状态。

表归 runtime 域（三库拓扑落 ``<db_runtime>``），连接走 ``db_pair("runtime")``。
``CREATE TABLE IF NOT EXISTS`` 幂等；失败抛出（不盖章、下次启动重试）。
"""
from __future__ import annotations

TABLE = "grape_t_a2a_event_dispatch"

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    repo_key VARCHAR(255) NOT NULL,\n"
    "    dispatch_key VARCHAR(96) NOT NULL,\n"
    "    pr_number VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    head_sha VARCHAR(80) NOT NULL DEFAULT '',\n"
    "    agent_type VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    event_seq BIGINT NOT NULL DEFAULT 0,\n"
    "    status VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    created_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    updated_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    UNIQUE (repo_key, dispatch_key)\n"
    ")"
)


def ensure_a2a_event_dispatch_dedupe_table() -> None:
    """建表（幂等）；失败抛出由迁移执行器不盖章重试。"""
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()
    log.info(f"202612210005: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_a2a_event_dispatch_dedupe_table() -> None:
    """post_check：表在场且关键列存在才盖章。"""
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "dispatch_key", "pr_number", "head_sha",
              "agent_type", "event_seq", "status"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"202612210005 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612210005 post_check 通过：{TABLE} 在位")