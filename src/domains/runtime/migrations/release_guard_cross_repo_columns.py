"""跨单审计表补 source/target repo_key 两列（迁移 202612070003）。

Issue #4844：跨仓归并/转交时源仓任务会话需要能在**目标仓既有 Issue** 上留痕。放行依据
之一是审计可追溯——`grape_t_release_guard_cross_issue_audit` 原有 `repo_key` 只记目标仓，
无法表达「源仓 → 目标仓」的跨仓关系。本迁移补：

- ``source_repo_key``：来源仓（= 发起写入的会话 token 的 repo_key）；
- ``target_repo_key``：目标仓（写入落点）。

归属：审计表归 runtime（读写同在 `src/domains/runtime/vcs/release_guard.py`），注册由
``src/api/db_setup.py`` 引导器做（``register_migration``）。

存量兼容：两列默认空串，旧行语义不变（旧行 `repo_key` 即目标仓）；写侧插入先尝试带新列，
缺列（迁移未跑到的存量库）自动退回旧列插入并留 WARNING——审计形态变化不阻断放行。
失败语义：补列失败抛出（不盖章，下次启动重试）；post_check 断言两列在位才盖章。
幂等：``_ensure_column`` 先探测再 ALTER，可重复执行。
"""
from __future__ import annotations

TABLE = "grape_t_release_guard_cross_issue_audit"
COLUMNS = (
    ("source_repo_key", "VARCHAR(255) DEFAULT ''"),
    ("target_repo_key", "VARCHAR(255) DEFAULT ''"),
)


def _columns(conn) -> set[str]:
    """后端无关的列名读取（SQLite PRAGMA / MySQL information_schema）。"""
    from src.api import db_setup as ds

    c = conn.cursor()
    if ds._mysql_backend():
        c.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name=%s",
            (TABLE,),
        )
        return {r[0] for r in c.fetchall()}
    return {r[1] for r in c.execute(f"PRAGMA table_info({TABLE})").fetchall()}


def add_cross_repo_columns(conn=None) -> None:
    """幂等补 source/target repo_key 两列（表不存在则先建表，依赖 202611260005 语义）。"""
    from contextlib import nullcontext

    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = ds._migration_conn("runtime", default=db)
    with (db_lock if conn is db else nullcontext()):
        if not _columns(conn):
            # 存量库可能尚未跑 202611260005（或该表被判归属跳过）——先在同一连接上按同一
            # DDL 建表 + 索引，否则 ALTER 会因缺表抛错、本迁移永不盖章。
            from src.domains.runtime.migrations.release_guard_audit_table import (
                _DDL, _INDEXES,
            )

            c = conn.cursor()
            c.execute(_DDL)
            for idx in _INDEXES:
                try:
                    c.execute(idx)
                except Exception:  # noqa: BLE001 - 索引名冲突不影响建表
                    pass
        c = conn.cursor()
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, force=True)
        conn.commit()


def verify_cross_repo_columns(conn=None) -> None:
    """后置校验：两列在位才盖章（同样校验 runtime owner 库）。"""
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = ds._migration_conn("runtime", default=db)
    cols = _columns(conn)
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202612070003 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202612070003 post_check 通过：{TABLE} source/target repo_key 两列在位")


MIGRATION = {
    "version": "202612070003",
    "name": "release-guard-audit-cross-repo-columns",
    "kind": "safe",
    "fn": add_cross_repo_columns,
    "domains": ("runtime",),
    "post_check": verify_cross_repo_columns,
}
