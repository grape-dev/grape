"""agent_tasks.sandbox_server_url 补列（迁移 202612070005）。

背景（2026-12-07 event #251 复盘）：沙箱回连地址（`GRAPE_SERVER_URL` 注入沙箱的值）
此前只有单一来源——worker 自己的回连地址（`CLOUD_WORKER_SERVER_URL`，常见内网）。但沙箱
所在网络随部署形态而异：SaaS DevBox 在 VPC 外（只能到公网 EIP/域名）、自部署 DevBox 与
cubesandbox 在 VPC 内（内网可达）、worker 自己往往到不了自己的 EIP（无 hairpin）。
所以「建箱前」worker 需要一个服务端给出的候选提示，配合自身候选列表试连、胜者缓存。

本迁移只加一列：`agent_tasks.sandbox_server_url`——入队时写入 `server_base_url`
（生产=域名 / 本机=EIP），作为 worker 候选列表中的一条（不覆盖 worker 的显式配置，
不改变任何现有列语义）。缺列时 worker 侧自动降级（候选列表少一条），故 kind=safe。

版本号 202612070005：取号前已 `git fetch origin dev`（尖端最高 202612070003；
本分支另有 202612070004 = install_pool_tables），按 #3759 口径取当日空闲号。
rebase 到 dev 尖端（83c5807ef6）后原号 202612070003 与 release-guard-audit-cross-repo-columns
占用冲突，顺延改号 005 与 db_setup 注册号一致。
幂等：`_ensure_column(strict=True)` 先探列；新装库由 `_AGENT_TASKS_DDL` 直接建出。
缺列必须抛（不盖章、下次启动重试）——否则 claim 侧 `_avail` 过滤会静默少列。
"""
from __future__ import annotations

TABLE = "agent_tasks"
COLUMN = "sandbox_server_url"
COLUMN_DDL = "TEXT DEFAULT ''"


def add_agent_tasks_sandbox_server_url(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    if conn is None:
        conn = db
    with lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE):
            raise RuntimeError(f"202612070005: 表 {TABLE} 不在本库（runtime 域补齐）")
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_agent_tasks_sandbox_server_url(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    if conn is None:
        conn = db
    cols = table_columns(conn.cursor(), TABLE) or []
    if COLUMN not in cols:
        raise RuntimeError(
            f"202612070005 post_check 未收敛：缺列 {TABLE}.{COLUMN}（不盖章，下次启动重试）")
    log.info(f"202612070005 post_check 通过：{TABLE}.{COLUMN} 在列")


MIGRATION = {
    "version": "202612070005",
    "name": "agent-tasks-sandbox-server-url",
    "kind": "safe",
    "fn": add_agent_tasks_sandbox_server_url,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_sandbox_server_url,
}