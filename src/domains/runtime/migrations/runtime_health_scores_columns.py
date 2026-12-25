"""runtime_health_scores 补 failed_tasks_effective / last_failure_at /
zero_delivery_tasks（迁移 202612150004，Issue #6808）。

read_score 的 SELECT 与 _persist_score 的 INSERT 都引用
failed_tasks_effective / last_failure_at / zero_delivery_tasks，但补列只登记在
冻结老轨 ``migrations_ddl.ALTERS_SKILL_ENGINE_COLUMNS``——存量库已被 legacy-stamp
（202610300001）盖帽，老轨整段不执行 → 存量库读健康分恒 ``1054 Unknown column``，
每请求一条 WARNING 并 100% 回落现算写库。新装库 CREATE TABLE 同缺
failed_tasks_effective / last_failure_at（#498 同源漂移）。

一次覆盖全部缺失字段：它们同属 read_score 的 SELECT 字段清单，漏补任一列
会让下一次缺列继续 1054。新装库由 ``db_setup`` 的 CREATE TABLE 直接带列；存量库由迁移 202612150004 补齐。
``_ensure_column`` 对已存在列直接跳过（不做类型收敛/MODIFY，避免重建表）。

类型口径：``last_failure_at`` 用 ``VARCHAR(64)``（对齐 ``env_probed_at`` 先例），
避开 MySQL ``TEXT + 非空 DEFAULT`` 的 ``allow_copy`` 规则；存量环境若已是 TEXT
则跳过不比对。``zero_delivery_tasks`` 按新装 DDL 的 ``NOT NULL DEFAULT 0`` 落地
（老轨 ALTER 是 nullable，两者语义差仅影响 NULL 容忍，不回溯改存量）。

归属：``runtime_health_scores`` 归 runtime（configs/table_ownership.json），补列
SQL 住 runtime 域 migrations 下（跨域守卫 P0-2）；注册由 ``src/api/db_setup.py`` 引导器做。

失败语义：非 owner 库（表缺失/跨库只读视图）抛 ``_NonOwnerObject`` → 执行器跳过
不盖章（绝不 ALTER 视图库），由 runtime 库收敛后下次启动重试；补列失败抛出
（不盖章、下次启动重试，禁止 try/except 吞）；post_check 断言
failed_tasks_effective / last_failure_at / zero_delivery_tasks 齐全才盖章
（Issue #3648 口径）。

幂等：``_ensure_column`` 先探列，存量库可重复执行不报错。

部署顺序（Issue #6808 Spec）：迁移（启动期 init_database）→
``python3 scripts/domain_view_freshness.py --check → --repair``（重建 mgmt/insight
的跨域视图列快照）→ 复核 → 重启 mgmt/worker。缺 ``--repair`` 则 owner 库补列后
mgmt 侧视图仍缺列、继续 1054。
"""
from __future__ import annotations

TABLE = "runtime_health_scores"

#: (列名, 列定义) —— 与 read_score SELECT / _persist_score INSERT 的字段一一对应。
COLUMNS = (
    ("failed_tasks_effective", "INTEGER NOT NULL DEFAULT 0"),
    ("last_failure_at", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("zero_delivery_tasks", "INTEGER NOT NULL DEFAULT 0"),
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 跨库只读视图）→ 抛错跳过不盖章，由 runtime 库收敛。"""
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），缺失列由 runtime 库补齐")


def add_runtime_health_scores_columns(conn=None) -> None:
    """幂等补齐 COLUMNS 各列（存量库首跑/重跑都安全）。"""
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = ds._migration_conn("runtime", default=db)
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_runtime_health_scores_columns(conn=None) -> None:
    """后置校验：COLUMNS 各列齐全才盖章；缺任一列即抛错（不盖章，下次启动重试）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612150004 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612150004 post_check 通过：{TABLE} 缺失列已全部在位（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202612150004",
    "name": "issue6808-runtime-health-scores-columns",
    "kind": "safe",
    "fn": add_runtime_health_scores_columns,
    "domains": ("runtime",),
    "post_check": verify_runtime_health_scores_columns,
}
