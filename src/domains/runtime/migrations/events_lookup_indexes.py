"""events 查询索引的注册式迁移（202612240005 / 202612240006，Issue #7419）。

这两条索引必须由注册式迁移建立：存量库已盖 legacy-stamp 202610300001，启动完全不跑
冻结老轨 ``_create_indexes()``，写在那里的补索引在生产存量库上不会存在（A2A 去重与
created_at 范围扫描退回全表扫），而新库 / CI 因老轨首跑全绿。老轨里的重复 DDL 同步
删除，使 ``_legacy_index_names()`` 与 ``LEGACY_INDEX_DDL_FROZEN`` 相等。

一条索引一个版本号：任一索引缺失只重跑它自己的迁移，post_check 也只校验本条索引，
版本台账能单独指出是哪条没建成。列序与老轨原行一致，避免同名不同定义。
"""
from __future__ import annotations

TABLE = "events"
INDEX_REPO_ISSUE_AGENT_STATUS = "idx_events_repo_issue_agent_status"
INDEX_CREATED_AT = "idx_events_created_at"

# MySQL 侧显式带前缀长度：三库拓扑下迁移走 db_registry 的兼容游标，
# mysql_compat「TEXT 建索引自动补 (191)」的特判不生效，不带前缀会 1170。
_DDL_SQLITE = {
    INDEX_REPO_ISSUE_AGENT_STATUS: (
        "CREATE INDEX IF NOT EXISTS idx_events_repo_issue_agent_status "
        "ON events(repo_key, issue_id, agent_type, status)"),
    INDEX_CREATED_AT: (
        "CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at)"),
}
_DDL_MYSQL = {
    INDEX_REPO_ISSUE_AGENT_STATUS: (
        "CREATE INDEX idx_events_repo_issue_agent_status "
        "ON events(repo_key(191), issue_id(191), agent_type(191), status(191))"),
    INDEX_CREATED_AT: (
        "CREATE INDEX idx_events_created_at ON events(created_at(191))"),
}


def _conn():
    """runtime 域连接：events 归 runtime，三库模式下 mgmt 连接里没有该表。"""
    from src.kernel.session_manager import db as _db
    from src.api.db_setup import _migration_conn

    return _migration_conn("runtime", default=_db)


def _ensure_index(index_name: str) -> None:
    """建本索引；``events`` 不在当前库时留痕返回，不 raise。

    缺表时 CREATE INDEX 必然 1146，索引没有可建的位置，重试也不会收敛，故按「表
    缺失」留痕即返回、不阻断盖章；表在位而索引建不出来才上抛不盖章（吞掉会「版本号
    盖死、热表继续逐行扫」，Issue #995 教训）。
    """
    from contextlib import nullcontext
    from src.kernel.config import log
    from src.kernel.session_manager import db as _db, db_lock
    from src.api.db_setup import _index_present, _mysql_backend, _table_present

    conn = _conn()
    with (db_lock if conn is _db else nullcontext()):
        c = conn.cursor()
        if not _table_present(c, TABLE):
            log.warning(
                f"[DDL_SKIP] `{TABLE}` 不在当前库，{index_name} 无处可建（缺表留痕，本次随迁移盖章）")
            return
        if _index_present(c, TABLE, index_name):
            log.info(f"{index_name} 已在位，跳过（幂等）")
        else:
            ddl = (_DDL_MYSQL if _mysql_backend() else _DDL_SQLITE)[index_name]
            try:
                c.execute(ddl)
            except Exception as e:  # noqa: BLE001 - 并发已建（1061）等价幂等
                if "1061" in str(e) or "already exists" in str(e).lower():
                    log.info(f"{index_name} 已存在（1061），视为建成")
                else:
                    conn.rollback()
                    raise
        conn.commit()


def _verify_index(index_name: str) -> None:
    """post_check：表在则索引必须在位，缺则 raise 不盖章（Issue #3648 口径）。

    表缺失与索引缺失分开处置：缺表时本条迁移本就没有可建的位置，不阻断盖章。
    """
    from src.kernel.config import log
    from src.api.db_setup import _index_present, _table_present

    conn = _conn()
    c = conn.cursor()
    if not _table_present(c, TABLE):
        log.warning(f"post_check: `{TABLE}` 不在当前库，跳过 {index_name} 在位校验")
        return
    if not _index_present(c, TABLE, index_name):
        raise RuntimeError(
            f"post_check 未收敛：{TABLE} 缺索引 {index_name}（不盖章，下次启动重试）")
    log.info(f"post_check 通过：{TABLE}.{index_name} 在位")


def ensure_events_repo_issue_agent_status_index() -> None:
    _ensure_index(INDEX_REPO_ISSUE_AGENT_STATUS)


def verify_events_repo_issue_agent_status_index() -> None:
    _verify_index(INDEX_REPO_ISSUE_AGENT_STATUS)


def ensure_events_created_at_index() -> None:
    _ensure_index(INDEX_CREATED_AT)


def verify_events_created_at_index() -> None:
    _verify_index(INDEX_CREATED_AT)


MIGRATION_REPO_ISSUE_AGENT_STATUS = {
    "version": "202612240005",
    "name": "issue7419-events-repo-issue-agent-status-index",
    "kind": "safe",
    "fn": ensure_events_repo_issue_agent_status_index,
    "domains": ("runtime",),
    "post_check": verify_events_repo_issue_agent_status_index,
}

MIGRATION_CREATED_AT = {
    "version": "202612240006",
    "name": "issue7419-events-created-at-index",
    "kind": "safe",
    "fn": ensure_events_created_at_index,
    "domains": ("runtime",),
    "post_check": verify_events_created_at_index,
}
