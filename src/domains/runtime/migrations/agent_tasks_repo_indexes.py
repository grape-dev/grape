"""Issue #6084：agent_tasks repo_key 前导复合索引（迁移 202612260001）。

实测 EXPLAIN 基线（Issue #6084 根因，生产运行库）：
  - 任务列表（worker 设备任务页）：
    ``SELECT ... FROM agent_tasks WHERE repo_key=? ORDER BY created_at DESC LIMIT ?``
    → type=ALL, key=NULL, rows=215395, Extra="Using where; Using filesort"
    （194k 行 / 2.1G 全表扫 + filesort，单条 SELECT 569s+ 仍在 executing）
  - 跨表报表（issue ⋈ agent_tasks）：agent_tasks 侧 type=ALL + Using temporary，
    根因之一是 ``issue.issue_number``（整型）× ``agent_tasks.issue_id``（"#123" 字符串）
    跨类型关联无法收敛，只能全表扫。

索引列序依据（最左前缀，#3813 同款口径：等值列在前、排序列在尾）：
  idx_agent_tasks_repo_created(repo_key, created_at)
    · repo_key 等值在最左——列表查询的 WHERE 等值 + 统计报表的仓库过滤共用；
    · created_at 排序列在尾——直接支撑 ORDER BY created_at DESC（反向扫描），
      LIMIT 分页读窗口，消 filesort。
  idx_agent_tasks_repo_issue(repo_key, issue_id)
    · (repo_key, issue_id) 双等值——跨表报表按 issue 集合批量探测 agent_tasks
      的定位键（issue 侧已有 idx_tasks_repo_issue(repo_key, issue_number) 唯一
      索引，join 两侧都有索引后不再单向走索引 + 全表扫）。

归档兜底说明（Issue C 档）：agent_tasks 的历史治理已由
``table_maintenance_tasks_loop``（7 天终态任务大字段置空 + 90 天整行删除，
Issue #357/#463）承担，本迁移不重建归档表（Out of Scope：不做分库分表）。

MySQL 在线 DDL：CREATE INDEX 为 INPLACE DDL（不锁 DML），2.1G 表建议低峰窗口
执行（生产侧操作时另评估磁盘增量与主从延迟）。MySQL 不支持
``CREATE INDEX IF NOT EXISTS``（1064），且 TEXT 列做索引键必须带前缀长度
（否则 1170）——repo_key / created_at / issue_id 三列**都是 TEXT**
（schema_ddl.py ``_AGENT_TASKS_DDL``），因此三列一律显式写 ``(191)`` 前缀：
``repo_key(191)`` / ``created_at(191)`` / ``issue_id(191)``（utf8mb4 前缀安全
上限口径）；重复索引按 1061 吞为幂等成功。SQLite 走 IF NOT EXISTS。

⚠️ 已知 MySQL 局限（交维护者决策，不在本迁移扩表）：前缀索引**不能**用于
``ORDER BY`` 排序（MySQL 只对完整列值的索引保证顺序），故 MySQL 侧
``WHERE repo_key=? ORDER BY created_at DESC`` 只能在 ``repo_key(191)`` 等值
收敛后对**窄行集**做 filesort，不再是 194k 行全表扫 + filesort 量级；要彻底
消掉 filesort 需把 ``created_at`` 从 TEXT 改 VARCHAR(64)（2.1G 表 COPY DDL，
超出本 Issue 范围）。SQLite 侧列无前缀限制，EXPLAIN 已验证无 filesort。
幂等：重跑零写入；失败必须抛出（不盖章，下次启动重试——#995 教训）。
"""
from __future__ import annotations

INDEXES_SQLITE = (
    ("CREATE INDEX IF NOT EXISTS idx_agent_tasks_repo_created "
     "ON agent_tasks(repo_key, created_at)"),
    ("CREATE INDEX IF NOT EXISTS idx_agent_tasks_repo_issue "
     "ON agent_tasks(repo_key, issue_id)"),
)

INDEXES_MYSQL = (
    ("CREATE INDEX idx_agent_tasks_repo_created "
     "ON agent_tasks(repo_key(191), created_at(191))"),
    ("CREATE INDEX idx_agent_tasks_repo_issue "
     "ON agent_tasks(repo_key(191), issue_id(191))"),
)

MIGRATION_VERSION = "202612260001"
MIGRATION_NAME = "agent-tasks-repo-composite-indexes"


def _db_setup():
    from src.api import db_setup

    return db_setup


def ensure_agent_tasks_repo_indexes() -> None:
    """在 owner 域（runtime）库建两条 repo_key 前导复合索引；幂等。

    失败必须抛出（不吞）——执行器约定「抛错=不盖章，下次启动重试」；
    吞了会「索引没建成、版本号却盖死」，任务列表/报表全表扫
    在生产永久存在（#995 教训、register_migration 自查五条之二）。
    """
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    ds = _db_setup()
    conn = ds._migration_conn("runtime", default=db)
    from contextlib import nullcontext

    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        is_mysql = ds._mysql_backend()
        for idx_sql in (INDEXES_MYSQL if is_mysql else INDEXES_SQLITE):
            idx_name = idx_sql.split("idx_agent_tasks_", 1)[1].split(" ", 1)[0]
            full_name = "idx_agent_tasks_" + idx_name
            if is_mysql:
                if ds._index_present(c, "agent_tasks", full_name):
                    continue
                try:
                    c.execute(idx_sql)
                except Exception as e:
                    if "1061" in str(e) or "already exists" in str(e).lower():
                        log.info(f"{full_name} 已存在（1061），视为建成")
                    else:
                        conn.rollback()
                        raise
            else:
                try:
                    c.execute(idx_sql)
                except Exception:
                    conn.rollback()
                    raise
        conn.commit()
    log.info(f"{MIGRATION_VERSION} agent_tasks repo_key 复合索引已在 owner 域（runtime）"
             "就位：[idx_agent_tasks_repo_created, idx_agent_tasks_repo_issue]")


def verify_agent_tasks_repo_indexes() -> None:
    """后置校验（Issue #3648 口径）：两条索引必须真的在位；缺则 raise 不盖章。

    SQLite 走 PRAGMA index_list；MySQL 查 information_schema.statistics
    （db_setup._index_present 已做双后端适配）。
    """
    from src.kernel.session_manager import db as _db

    ds = _db_setup()
    conn = ds._migration_conn("runtime", default=_db)
    c = conn.cursor()
    missing = [
        name for name in ("idx_agent_tasks_repo_created", "idx_agent_tasks_repo_issue")
        if not ds._index_present(c, "agent_tasks", name)
    ]
    if missing:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：缺索引 {missing}"
            "（不盖章，下次启动重试）")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": ensure_agent_tasks_repo_indexes,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_repo_indexes,
}
