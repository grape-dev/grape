"""Issue #6158：任务提交绑定表（grape_t_task_commit_bindings）。

认领/建树成功后写入任务隔离工作区与提交三元组（workspace_id + task_sha +
head_ref/base_ref），供 ``tasks current`` 自省与
``GET /api/tasks/commit-binding`` 独立权威读回；``task_sha`` 同时是
``expected_old_sha`` 原子校验（CAS）的比较基准。

归属：``grape_t_task_commit_bindings`` 归 runtime（``configs/table_ownership.json``）。
补建表 SQL 住本域 migrations（跨域守卫 P0-2），注册由
``src/api/db_setup.py`` 引导器做（``register_migration``）。新装库由
``src/domains/runtime/schema_ddl.py::_AGENT_TASK_COMMIT_BINDINGS_DDL`` 直接带表，
本迁移只服务存量库。

幂等：``CREATE TABLE IF NOT EXISTS`` 可重复执行；post_check 断言表在位才盖章，
否则不盖章并在下次启动重试（Issue #3648 建表迁移口径）。
"""
from __future__ import annotations

TABLE = "grape_t_task_commit_bindings"


def create_table(conn=None) -> None:
    """幂等建 ``grape_t_task_commit_bindings``。

    共享进程库上取 ``db_lock``（对标 ``db_setup._fn_create_webhook_inbox_table``），
    避免启动期多线程建表并发窗口；三库模式用 owner 连接时无需进程锁。
    """
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.config import log

    if conn is None:
        from src.kernel.session_manager import db

        conn = db
    conn = ds._migration_conn("runtime", default=conn)
    with (ds.db_lock if conn is ds.db else nullcontext()):
        c = conn.cursor()
        c.execute(ds._AGENT_TASK_COMMIT_BINDINGS_DDL)
        conn.commit()
    log.info(f"Ensured table {TABLE} (Issue #6158)")


def verify_table(conn=None) -> None:
    """post_check：表在位才盖章。"""
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.config import log

    if conn is None:
        from src.kernel.session_manager import db

        conn = db
    conn = ds._migration_conn("runtime", default=conn)
    with (ds.db_lock if conn is ds.db else nullcontext()):
        if not ds._table_present(conn.cursor(), TABLE):
            raise RuntimeError(
                f"{TABLE} 缺失（建表迁移未生效，不盖章，下次启动重试）")
    log.info(f"202612080002 post_check 通过：{TABLE} 在位")


MIGRATION = {
    "version": "202612080002",
    "name": "issue6158-task-commit-bindings-table",
    "kind": "safe",
    "fn": create_table,
    "domains": ("runtime",),
    "post_check": verify_table,
}
