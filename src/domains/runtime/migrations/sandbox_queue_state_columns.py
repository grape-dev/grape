"""agent_tasks 容量预检排队闭环三列（迁移 202612020003，Issue #5400）。

背景：容量预检超限的任务被 ``requeue(force=True)`` 回池后没有任何退避/唤醒状态，
worker 以 ≈3.7s 节奏反复 claim→throttle→requeue（现场 46 次空转后静默 100 分钟）。
调度闭环需要三个可被认领 SQL 过滤的状态列：

- ``queue_throttle_streak INTEGER DEFAULT 0``：连续容量预检 throttle 次数（≥3 停放）；
- ``queue_parked_until TEXT DEFAULT NULL``：停放截止时刻（到期或槽位释放唤醒后清空）；
- ``queue_long_alerted_at TEXT DEFAULT NULL``：长排队（>900s）告警幂等键（每轮 1 条）。

为什么用列而不是 ``errors`` JSON：认领候选枚举必须在 SQL 阶段过滤停放任务，
否则停在队首的任务会反复占掉候选窗口名额，把可认领任务挤到窗口外。

- 新装库由 ``schema_ddl._AGENT_TASKS_DDL`` 直接带列，本迁移只服务存量库；
- 旧库/精简测试 schema 缺列时运行时模块（``engine/sandbox_queue``）全部退化为
  no-op，不阻塞认领/回队主路径。

归属：agent_tasks 归 runtime（configs/table_ownership.json），补列 SQL 住本域
migrations 下；注册由 src/api/db_setup.py 字面量登记。

版本号：取号时基线（dev-zj-sandbox 尖端）末号为 202612020002，顺延取
202612020003。合入 dev 后最终基线已同时占用 202612030001 / 202612040001 /
202612040002——202612020003 与三者互不撞号，执行器按「未在台账即执行」
处理乱序 pending（db_setup 迁移台账无跳号风险，QA I-4 核验），保留不再重排
（重排会改写已推送历史）。
"""
from __future__ import annotations

TABLE = "agent_tasks"
COLUMNS = (
    ("queue_throttle_streak", "INTEGER DEFAULT 0"),
    ("queue_parked_until", "TEXT DEFAULT NULL"),
    ("queue_long_alerted_at", "TEXT DEFAULT NULL"),
)


def _columns_of(c) -> set:
    """探列单一入口（双后端），不裸发 PRAGMA（MySQL 下 PRAGMA 不成立）。"""
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 跨库只读视图）→ 跳过不盖章，由 runtime 库收敛。"""
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），Issue #5400 队列状态列由 runtime 库补齐")


def add_sandbox_queue_state_columns(conn=None) -> None:
    """幂等补三列（失败即抛，不盖章）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_sandbox_queue_state_columns(conn=None) -> None:
    """后置校验：三列在位才盖章（缺列/非属主抛错，下次启动重试）。"""
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612020003 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")