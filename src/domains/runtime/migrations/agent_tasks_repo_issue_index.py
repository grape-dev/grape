"""agent_tasks 的 (repo_key, issue_id) 组合索引（迁移 202612150002）。

Issue #6864 实测 EXPLAIN 基线：取消端点（`routes/issues.py::_cancel_issue_agents`）
的 SELECT 与
``UPDATE agent_tasks SET status='cancelled' WHERE repo_key=? AND issue_id=? AND status IN (...)``
只有 ``idx_agent_tasks_status`` 单列可用——``idx_agent_tasks_repo_status`` 等仓库
维度索引全部登记在老轨 ``_create_indexes()``，存量库（legacy-stamp 202610300001）
永不执行（与 Issue #3794 的 ``idx_agent_tasks_event_seq_status`` 同型缺口）。于是
取消 UPDATE 退化为 status 索引大范围扫描 + Using temporary（rows=767），单条持
InnoDB 行锁 69–81s，把 ``/api/tasks/complete`` 的 PK 更新堵成 151s 的
db_lock 持有（探活 30s×5 轮全饿死，四台主控同期归零）。

``(repo_key, issue_id)`` 双等值最左即可命中（rows≈1），取消/终态收口共用。
MySQL 建索引走 INPLACE（在线，不锁 DML）；TEXT 列必须带 (191) 前缀（1170），
这里不依赖 mysql_compat 的自动前缀特判，显式写死（与 202611240009 同口径）。
幂等：SQLite IF NOT EXISTS；MySQL 探测在位即跳过，1061（并发已建）视为建成。
"""
from __future__ import annotations

TABLE = "agent_tasks"
INDEX_NAME = "idx_agent_tasks_repo_issue"
INDEX_MYSQL = (
    "CREATE INDEX idx_agent_tasks_repo_issue "
    "ON agent_tasks(repo_key(191), issue_id(191))")
INDEX_SQLITE = (
    "CREATE INDEX IF NOT EXISTS idx_agent_tasks_repo_issue "
    "ON agent_tasks(repo_key, issue_id)")


def _index_present(c, table: str, index_name: str) -> bool:
    """索引是否已存在（MySQL 查 information_schema，SQLite 查 PRAGMA）。"""
    try:
        from src.api.db_setup import _mysql_backend
        if _mysql_backend():
            row = c.execute(
                "SELECT 1 FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? LIMIT 1",
                (table, index_name)).fetchone()
            return bool(row)
        return any(r[1] == index_name
                   for r in c.execute(f"PRAGMA index_list('{table}')").fetchall())
    except Exception:  # noqa: BLE001 - 判不出存在性按「不存在」处理，1061/幂等兜底
        return False


def ensure_agent_tasks_repo_issue_index() -> None:
    """在 owner 域（runtime）库建 (repo_key, issue_id) 组合索引；幂等。

    索引建不出来必须 raise（不盖章，下次启动重试）——吞掉异常会「版本号盖死、
    取消 UPDATE 继续逐行扫」（Issue #995 教训）。
    """
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(TABLE):
            log.info(f"[DDL_SKIP] `{TABLE}`: 归属 runtime，非本域跳过建索引")
            return
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    from src.api.db_setup import _mysql_backend
    with db_lock:
        c = db.cursor()
        if _index_present(c, TABLE, INDEX_NAME):
            log.info(f"{INDEX_NAME} 已在位，跳过（幂等）")
        else:
            try:
                c.execute(INDEX_MYSQL if _mysql_backend() else INDEX_SQLITE)
            except Exception as e:  # noqa: BLE001
                if "1061" in str(e) or "already exists" in str(e).lower():
                    log.info(f"{INDEX_NAME} 已存在（1061），视为建成")
                else:
                    db.rollback()
                    raise
        db.commit()
    log.info(f"202612150002 {INDEX_NAME} 已在 owner 域（runtime）就位")


def verify_agent_tasks_repo_issue_index() -> None:
    """后置校验（Issue #3648 口径）：索引必须真的在位；缺则 raise 不盖章。

    SQLite 走 PRAGMA index_list；MySQL 由 mysql_compat 将 PRAGMA 翻译为
    information_schema（结果形状与 sqlite 对齐，db_setup 既有先例）。
    """
    from src.kernel.session_manager import db as conn

    cur = conn.cursor()
    rows = cur.execute(f"PRAGMA index_list({TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    if INDEX_NAME not in names:
        raise RuntimeError(
            f"索引 {INDEX_NAME} 未在 {TABLE} 上建立（后置校验失败；不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612150002",
    "name": "issue6864-agent-tasks-repo-issue-index",
    "kind": "safe",
    "fn": ensure_agent_tasks_repo_issue_index,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_repo_issue_index,
}
