"""runtime_health_scores 的零有效交付计数列（迁移 202612150001）。

Issue #6405 的 ``zero_delivery_tasks`` 原先只登记在
`src/domains/runtime/migrations_ddl.py::ALTERS_SKILL_ENGINE_COLUMNS`（冻结老轨，
消费点 ``db_setup._migrate_tables()``）：存量库已盖 legacy-stamp（202610300001），
老轨整段不执行 → 列永远不存在，而 ``health_scorer`` 的读侧 SELECT 与
``_persist_score`` 的 INSERT 都带该列 → 每次读健康分 1054
``Unknown column 'zero_delivery_tasks'``（Issue #6864 现场实测 40 分钟 69 次），
读路径 except 后落入 ``_compute_and_persist`` 现算风暴，加重 DB 负载。

口径与 202611240006（Issue #3773 ACP 指标列，同型缺陷）一致：改注册式迁移，
冻结常量不再保留该行；失败要抛出（不盖章、下次启动重试）；post_check 断言
列齐全才盖章（Issue #3648）。

幂等：``_ensure_column`` 先探列，可重复执行。
归属：runtime_health_scores 归 runtime（configs/table_ownership.json），
``domains=("runtime",)``：三库拓扑下由 runtime 域进程执行。
"""
from __future__ import annotations

TABLE = "runtime_health_scores"
#: 与读侧 SELECT / 写侧 INSERT 的字段一一对应（数值计数，INTEGER）。
COLUMNS = (
    ("zero_delivery_tasks", "INTEGER DEFAULT 0"),
)


def _columns_of(c, table: str) -> list:
    """当前表的列名（探列单一入口；MySQL 由 kernel mysql_compat 翻译）。"""
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_runtime_health_scores_zero_delivery_column(conn=None) -> None:
    """幂等补列（存量库首跑/重跑都安全）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        # 三库边界：表不在本库 / 在本库是只读视图 → 跳过不盖章，由 runtime 库收敛。
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"zero_delivery_tasks 列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_runtime_health_scores_zero_delivery_column(conn=None) -> None:
    """后置校验：列齐全才盖章；缺列即抛错（不盖章，下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202612150001 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612150001 post_check 通过：{TABLE} zero_delivery_tasks 列在位")


MIGRATION = {
    "version": "202612150001",
    "name": "issue6864-zero-delivery-column",
    "kind": "safe",
    "fn": add_runtime_health_scores_zero_delivery_column,
    "domains": ("runtime",),
    "post_check": verify_runtime_health_scores_zero_delivery_column,
}
