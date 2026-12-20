"""agent_tasks 的 LOWER(repo_key) 认领索引（迁移 202612170008，Issue #7246）。

认领 SQL 在 SQLite 上以 ``LOWER(t.repo_key) IN (...)`` 与 Python 判官统一大小写口径；
MySQL 按 ``*_ci`` collation 已是大小写不敏感，认领谓词用原列 ``t.repo_key``（见
``_claim_repo_key_expr``），避免表达式使既有索引失效。
``idx_agent_tasks_repo_status``（repo_key, status）以原始 repo_key 建键，不服务该
表达式过滤，EXPLAIN 退化为 ``idx_agent_tasks_runtime_status``（runtime_id, status），
每次认领扫描全部 queued 行而不是仅候选仓库的行。认领是派发高频路径，队列越大扫描
越重，故补 ``(runtime_id, LOWER(repo_key), status)`` 组合索引：runtime_id 是认领
SQL 的常量等值（0=未派发），后两列让优化器按候选仓库 + queued 精确定位。

MySQL 的表达式键不允许直接引用 TEXT 列，需生成列 + 查询改写；生成列属
Issue #7246 Spec 的 Out of Scope，故本迁移在 MySQL 上不建索引，认领改用原列并
走既有 (repo_key, status) 索引（正确性不受影响）；残留风险仅在非 ASCII 大小写
变体（取决于列 collation），由数据与测试运维域另判。
"""
from __future__ import annotations

TABLE = "agent_tasks"
INDEX_NAME = "idx_agent_tasks_run_repo_lower_status"
INDEX_SQLITE = (
    f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
    "ON agent_tasks(runtime_id, LOWER(repo_key), status)")


def _physical_table_name(logical: str) -> str:
    """逻辑表名 → 当前 schema mode 下的物理表名（与 ``qualify_sql`` 同源）。

    ``qualify_sql`` 只改写 ``PRAGMA table_info``、CREATE INDEX 的 ON 位置等语法位置，
    ``PRAGMA index_list('<name>')`` 的单引号字面量原样透传。schema mode 下
    ``CREATE INDEX ... ON agent_tasks`` 已落成 ``rt_agent_tasks`` 上的索引，
    存在性判定必须查同一个物理名，否则后置校验恒判未建、迁移无法盖章。
    """
    from src.kernel import db as _db
    return _db.table(_db.TABLE_REGISTRY.get(logical, _db.SCHEMA_RUNTIME), logical)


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
                   for r in c.execute(
                       f"PRAGMA index_list('{_physical_table_name(table)}')").fetchall())
    except Exception:  # noqa: BLE001 - 判不出存在性按「不存在」处理，1061/幂等兜底
        return False


def ensure_agent_tasks_repo_lower_index() -> None:
    """在 owner 域（runtime）库建 (runtime_id, LOWER(repo_key), status) 索引；SQLite 幂等，MySQL 跳过。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock
    from src.api.db_setup import _mysql_backend

    if _mysql_backend():
        log.info(f"[DDL] {INDEX_NAME} 跳过：MySQL 表达式键不支持 TEXT 列（生成列属 Out of Scope）")
        return

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(TABLE):
            log.info(f"[DDL_SKIP] `{TABLE}`: 归属 runtime，非本域跳过建索引")
            return
    except Exception as e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建索引: {e}")

    with db_lock:
        c = db.cursor()
        if _index_present(c, TABLE, INDEX_NAME):
            log.info(f"{INDEX_NAME} 已在位，跳过（幂等）")
        else:
            try:
                c.execute(INDEX_SQLITE)
            except Exception as e:  # noqa: BLE001
                _msg = str(e).lower()
                if "already exists" in _msg or "1061" in _msg:
                    log.info(f"{INDEX_NAME} 已存在，视为建成")
                else:
                    db.rollback()
                    raise
        db.commit()
    log.info(f"202612170008 {INDEX_NAME} 已在 owner 域（runtime）就位")


def verify_agent_tasks_repo_lower_index() -> None:
    """后置校验：SQLite 上索引必须真的在位；MySQL 跳过（本迁移不建）。"""
    from src.kernel.session_manager import db as conn
    from src.api.db_setup import _mysql_backend

    if _mysql_backend():
        return
    cur = conn.cursor()
    if not _index_present(cur, TABLE, INDEX_NAME):
        raise RuntimeError(
            f"索引 {INDEX_NAME} 未在 {TABLE} 上建立（后置校验失败；不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612170008",
    "name": "issue7246-agent-tasks-repo-lower-index",
    "kind": "safe",
    "fn": ensure_agent_tasks_repo_lower_index,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_repo_lower_index,
}
