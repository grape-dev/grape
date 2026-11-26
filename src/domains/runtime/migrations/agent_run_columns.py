"""agent_tasks.run_id/generation + takeover_sessions.run_id 补列（迁移 202611250013）。

Issue #4362：finish artifact 服务端权威校验 + run_id 贯穿。
版本号说明：原取 202611250001，与基线 events-cascade-compensation-columns 撞号
（同号后登记者会被版本台账判「已执行」永久跳过）；基线已占用
202611250001..202611250011，本迁移顺延取下一个空闲号 202611250013。

- ``agent_tasks.run_id``（VARCHAR(64)）：takeover claim 时服务端生成（uuid4），
  经 ``GRAPE_RUN_ID`` 注入执行环境，commit trailer / PR body 标记块回读比对的锚点；
- ``agent_tasks.generation``（INT）：与 #4361 的 lease/generation 同批字段
  （run_id 与 generation 同事务生成；#4361 未合入前由 run_identity 首生成记 1）；
- ``takeover_sessions.run_id``（VARCHAR(64)）：PR → run_id → takeover session
  反查链路的落点（``GET /api/runs/{run_id}`` 读侧消费）。

列不存在时代码侧（run_identity / runs 路由）已经探列降级，本迁移失败要抛出
（不盖章、下次启动重试）；``post_check`` 断言 3 列齐全才盖章（Issue #3648 口径）。
幂等：``_ensure_column`` 先探列，可重复执行。``domains=("runtime",)``：
两表都归 runtime（configs/table_ownership.json），三库拓扑下由 runtime 域进程执行。
"""
from __future__ import annotations

TABLE_COLUMNS = (
    ("agent_tasks", "run_id", "VARCHAR(64) DEFAULT ''"),
    ("agent_tasks", "generation", "INT DEFAULT 0"),
    ("takeover_sessions", "run_id", "VARCHAR(64) DEFAULT ''"),
)


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns
    return table_columns(c, table)


def add_agent_run_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    if conn is None:
        conn = db
    with lock:
        c = conn.cursor()
        for table, col, ddl in TABLE_COLUMNS:
            if not ds._table_present(c, table):
                raise RuntimeError(
                    f"202611250013: 表 {table} 不在本库（agent run 列由 runtime 域补齐）")
            ds._ensure_column(c, table, col, ddl, strict=True)
        conn.commit()


def verify_agent_run_columns(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    if conn is None:
        conn = db
    c = conn.cursor()
    missing = []
    for table, col, _ddl in TABLE_COLUMNS:
        if col not in _columns_of(c, table):
            missing.append(f"{table}.{col}")
    if missing:
        raise RuntimeError(
            f"202611250013 post_check 未收敛：缺列 {missing}（不盖章，下次启动重试）")
    log.info("202611250013 post_check 通过：agent_tasks.run_id/generation + "
             "takeover_sessions.run_id 齐全")


MIGRATION = {
    "version": "202611250013",
    "name": "issue4362-agent-run-columns",
    "kind": "safe",
    "fn": add_agent_run_columns,
    "domains": ("runtime",),
    "post_check": verify_agent_run_columns,
}
