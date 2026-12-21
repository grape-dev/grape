"""PR 评论双事件派发幂等台账（迁移 202612170002，Issue #6880）。

同一条 PR note 可能先后以 ``pull_request_updated`` 与 ``note_hook_pr`` 两个事件
到达：前者通常不带 note id，后者带。派发层需要把这一对折叠成一次审查，同时
又不把同 head 上两条不同 note 的审查互相吞掉。台账键为
``(repo_key, pr_number, head_sha, note_id, agent_type)``；note id 缺失的事件与
窗口内同 (repo, pr, head, agent) 的具名 note 互为重复（见模块
``pr_note_dispatch_dedupe`` 的判定说明）。

表归 runtime 域（三库拓扑落 ``<db_runtime>``），连接走 ``db_pair("runtime")``。
``CREATE TABLE IF NOT EXISTS`` 幂等；失败抛出（不盖章、下次启动重试），
只进冻结老轨 ``_NEW_TABLES`` 对已盖 stamp 的库无效。
"""
from __future__ import annotations

TABLE = "grape_t_pr_note_dispatch"

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    repo_key VARCHAR(255) NOT NULL,\n"
    "    pr_number VARCHAR(64) NOT NULL,\n"
    "    head_sha VARCHAR(80) NOT NULL,\n"
    "    note_id VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    agent_type VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    event_seq BIGINT NOT NULL DEFAULT 0,\n"
    "    created_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    UNIQUE (repo_key, pr_number, head_sha, note_id, agent_type)\n"
    ")"
)


def ensure_pr_note_dispatch_dedupe_table() -> None:
    """建表（幂等）；失败抛出由迁移执行器不盖章重试。"""
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()
    log.info(f"202612170002: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_pr_note_dispatch_dedupe_table() -> None:
    """post_check：表在场且关键列存在才盖章。"""
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "pr_number", "head_sha", "note_id", "agent_type", "event_seq"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"202612170002 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612170002 post_check 通过：{TABLE} 在位")