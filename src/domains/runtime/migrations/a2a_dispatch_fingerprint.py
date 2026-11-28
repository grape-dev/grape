"""A2A 派发 fingerprint 幂等台账表（迁移 202611280003，Issue #4909）。

背景：A2A 派发幂等台账（``UNIQUE(repo_key, fingerprint)``）必须对存量库生效。
只把 DDL 加进冻结老轨 ``_NEW_TABLES`` 对已盖 legacy-stamp 的库无效（#4088/#785/
#995 同型判例），表永不创建 → 并发去重静默失效。故注册 safe 迁移，幂等
``CREATE TABLE IF NOT EXISTS``；失败抛出（不盖章、下次启动重试）。

表归 runtime 域（三库拓扑落 ``<db_runtime>``），连接走 ``db_pair("runtime")``。
"""
from __future__ import annotations

TABLE = "grape_t_a2a_dispatch_fingerprint"

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    repo_key VARCHAR(255) NOT NULL,\n"
    "    fingerprint VARCHAR(80) NOT NULL,\n"
    "    issue_id VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    agent_type VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    event_seq BIGINT NOT NULL DEFAULT 0,\n"
    "    status VARCHAR(32) NOT NULL DEFAULT 'claimed',\n"
    "    window_seconds INTEGER NOT NULL DEFAULT 120,\n"
    "    first_seen_at VARCHAR(40) NOT NULL DEFAULT '',\n"
    "    last_seen_at VARCHAR(40) NOT NULL DEFAULT '',\n"
    "    UNIQUE (repo_key, fingerprint)\n"
    ")"
)


def ensure_a2a_dispatch_fingerprint_table() -> None:
    """建表（幂等）；失败抛出由迁移执行器不盖章重试。"""
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()
    log.info(f"202611280003: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_a2a_dispatch_fingerprint_table() -> None:
    """post_check：表在场且关键列存在才盖章。"""
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "fingerprint", "event_seq", "first_seen_at"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"202611280003 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611280003 post_check 通过：{TABLE} 在位")