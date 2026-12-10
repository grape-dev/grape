"""agent_tasks.skill_allow_user 补列（迁移 202611260016，Issue #4040）。

场景/自动化任务按名字解析技能时必须沿用入队时的 ``allow_user`` 口径：
入队侧（scheduler/event_pipeline）已传 ``allow_user=False`` 只认 repo→official，
但 claim 物化（``_attach_skill_obs`` / ``runtime_task_skill_zip``）与
``verify_skill_materializable`` 只能从任务行判断是否允许个人档——入参不落库时
claim 默认按 ``allow_user=True`` 重新解析，同名 user 技能会被重新绑定并生成
其 ``skill_key``/zip，抵消场景禁个人档的主目标。

本迁移只负责补列（幂等）：新库由 ``runtime/schema_ddl._AGENT_TASKS_DDL`` 直接带
``skill_allow_user INTEGER NOT NULL DEFAULT 1``；存量库靠本条注册式迁移补列
（legacy 轨道已盖 stamp，不会执行）。默认 1 保持 #367 历史任务行为。
"""
from __future__ import annotations

from src.kernel.config import log

TABLE = "agent_tasks"
COLUMN = "skill_allow_user"
COLUMN_DDL = "INTEGER DEFAULT 1"


def add_skill_allow_user_column(conn=None) -> None:
    """幂等补 ``agent_tasks.skill_allow_user``（owner 域=runtime）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        # 三库拓扑：agent_tasks 归 runtime 基表；非 owner 库是跨库视图，跳过等 owner 补。
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202611260016: {TABLE} 在本库非基表，{COLUMN} 由 runtime owner 库补齐")
            return
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_skill_allow_user_column(conn=None) -> None:
    """后置校验：owner 基表含该列才盖章（Issue #3648 口径）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            return
        if not ds._uc_has_column(c, TABLE, COLUMN):
            raise RuntimeError(
                f"202611260016 post_check 未收敛：{TABLE} 缺列 {COLUMN}"
                f"（不盖章，下次启动重试）")
    log.info(f"202611260016 post_check 通过：{TABLE}.{COLUMN} 在位")
