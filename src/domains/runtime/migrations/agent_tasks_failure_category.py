"""agent_tasks.failure_category 补列（登记式迁移 202612040004，Issue #4888）。

价值：健康分聚合需要区分「沙箱平台限流/资源耗尽」与「引擎自身失败」。历史污染行
（17953/17954）没有失败类别列，只能靠 events.failure_info 结构化证据一次性订正并
标记类别；运行期也用它防止业务失败被错误排除。

幂等：`_ensure_column` 先探列；post_check 断言列存在才盖章。
"""
from __future__ import annotations

TABLE = "agent_tasks"
COLUMN = "failure_category"
COLUMN_DDL = "TEXT DEFAULT ''"

MIGRATION_VERSION = "202612040004"
MIGRATION_NAME = "issue4888-agent-tasks-failure-category"


def _db_setup():
    from src.api import db_setup

    return db_setup


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    ds = _db_setup()
    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），failure_category 列由 runtime 库补齐")


def add_agent_tasks_failure_category(conn=None) -> None:
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    ds = _db_setup()
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL,
                          strict=True, raise_on_guard=True)
        conn.commit()


def verify_agent_tasks_failure_category(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    _assert_owner_base_table(c)
    if COLUMN not in _columns_of(c):
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺列 {COLUMN}"
            "（不盖章，下次启动重试）")
    log.info(f"{MIGRATION_VERSION} post_check 通过：{TABLE}.{COLUMN} 已存在")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": add_agent_tasks_failure_category,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_failure_category,
}
