"""agent_tasks.event_seq 域混用审计列（迁移 202612110001）。

背景（Issue #6617）：沙箱执行路径回写 ``agent_tasks.event_seq`` 时未校验 live
序号域，任务行出现 9 亿量级非 live 值（如 t_41647e3af2a9 的 900044563），
``events detail`` 按该 seq 查询恒 404，审计链只剩 task_id 可定位。

本迁移为存量库补两列，配合写入侧的 live 域校验：
- ``sandbox_local_seq``：被拒绝的非 live 原始序号，保留取证值；
- ``seq_domain_mismatch``：拒绝原因（空=通过校验）。
缺列时写入侧按列探测自动跳过，任务仍可入队，故 kind=safe。

取号前已核对 db_setup 已注册版本，202612110001 当日空闲。
幂等：``_ensure_column(strict=True)`` 先探列；新装库由 ``_AGENT_TASKS_DDL`` 直接建出。
缺列必须抛（不盖章、下次启动重试），避免写入侧静默少列。
"""
from __future__ import annotations

TABLE = "agent_tasks"
COLUMNS = (
    ("sandbox_local_seq", "INTEGER DEFAULT NULL"),
    ("seq_domain_mismatch", "TEXT DEFAULT ''"),
)


def add_agent_tasks_event_seq_domain(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    if conn is None:
        conn = db
    with lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE):
            raise RuntimeError(f"202612110001: 表 {TABLE} 不在本库（runtime 域补齐）")
        for column, column_ddl in COLUMNS:
            ds._ensure_column(c, TABLE, column, column_ddl, strict=True)
        conn.commit()


def verify_agent_tasks_event_seq_domain(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    if conn is None:
        conn = db
    cols = table_columns(conn.cursor(), TABLE) or []
    missing = [column for column, _ in COLUMNS if column not in cols]
    if missing:
        raise RuntimeError(
            f"202612110001 post_check 未收敛：缺列 {TABLE}.{missing}（不盖章，下次启动重试）")
    log.info(f"202612110001 post_check 通过：{TABLE}.{', '.join(c for c, _ in COLUMNS)} 在列")


MIGRATION = {
    "version": "202612110001",
    "name": "agent-tasks-event-seq-domain",
    "kind": "safe",
    "fn": add_agent_tasks_event_seq_domain,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_event_seq_domain,
}
