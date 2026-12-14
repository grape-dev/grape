"""建 `grape_t_issue_external_sync` 补挂状态表到 runtime 域库（迁移 202612070007）。

背景（Issue #6336，reland #3561）：建单主链路改为「平台先落库立即返回 + 预分配
issue_number + GitCode Issue 异步补挂/降级」。请求周期只做本地可完成的工作，权威
外部建单与卡键迁移由后台按 `grape_t_issue_external_sync` 行的状态机（pending→syncing→
synced/failed）推进。没有落点表时，补挂状态无处记录、失败无处退避，等于降级静默。

表归 runtime 域（`configs/table_ownership.json` owner=runtime），连接走
`db_pair("runtime")`（三库模式落到 runtime 库、单库模式落到进程默认库），与
``ensure_pr_review_dedupe_guard_table`` 同范本。

版本号：202612070007 —— base 已占 202612070001/002/003，本号顺延未占用
（取号前已 `git fetch` + `grep version=` 核对）。

- 全新库首跑已有 `_NEW_TABLES` 建过表，``IF NOT EXISTS`` 重跑零写入；
- 失败必须抛出（不盖章、下次启动重试，Issue #995 口径）；
- ``post_check`` 断言表与索引在场才盖章。
"""
from __future__ import annotations

_TABLE = "grape_t_issue_external_sync"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id                 TEXT PRIMARY KEY,
    repo_key           TEXT NOT NULL,
    owner              TEXT DEFAULT '',
    repo               TEXT DEFAULT '',
    provider           TEXT DEFAULT '',
    preassigned_number INTEGER NOT NULL DEFAULT 0,
    issue_number       TEXT DEFAULT '',
    title              TEXT DEFAULT '',
    body               TEXT DEFAULT '',
    assignee           TEXT DEFAULT '',
    creator            TEXT DEFAULT '',
    scene_id           TEXT DEFAULT '',
    scene_name         TEXT DEFAULT '',
    trigger_pipeline   INTEGER NOT NULL DEFAULT 1,
    status             TEXT NOT NULL DEFAULT 'pending',
    attempts           INTEGER DEFAULT 0,
    next_retry_at      REAL DEFAULT 0,
    last_error         TEXT DEFAULT '',
    created_at         TEXT DEFAULT '',
    updated_at         TEXT DEFAULT ''
)
"""

_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS idx_issue_external_sync_status "
    f"ON {_TABLE}(status, next_retry_at)",
    f"CREATE INDEX IF NOT EXISTS idx_issue_external_sync_repo "
    f"ON {_TABLE}(repo_key, preassigned_number)",
)

INDEX_NAMES = (
    "idx_issue_external_sync_status",
    "idx_issue_external_sync_repo",
)

_COLUMNS = (
    "id", "repo_key", "owner", "repo", "provider", "preassigned_number",
    "issue_number", "title", "body", "assignee", "creator", "scene_id",
    "scene_name", "status", "attempts", "next_retry_at", "last_error",
    "created_at", "updated_at",
)


def ensure_issue_external_sync_table() -> None:
    """在 owner 域（runtime）库建表 + 索引；幂等。"""
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        for idx in _INDEXES:
            try:
                c.execute(idx)
            except Exception as exc:  # noqa: BLE001 - 索引名冲突不影响建表
                log.warning(f"202612070007 建索引跳过: {exc}")
        db.commit()
    log.info(f"202612070007: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _postcheck_issue_external_sync(conn=None) -> list:
    """后置校验：表与两个索引都在位才盖章（缺任一不盖章，下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    if conn is None:
        conn, _lock = db_pair("runtime")
    cur = conn.cursor()
    rows = cur.execute(f"PRAGMA table_info({_TABLE})").fetchall()
    if not rows:
        raise RuntimeError(
            f"202612070007 post_check 未收敛：{_TABLE} 表不存在"
            "（不盖章，下次启动重试）")
    existing = {r[1] for r in rows}
    missing_cols = [c for c in _COLUMNS if c not in existing]
    if missing_cols:
        raise RuntimeError(
            f"202612070007 post_check 未收敛：{_TABLE} 缺列 {missing_cols}")
    existing_idx = {r[1] for r in cur.execute(f"PRAGMA index_list({_TABLE})").fetchall()}
    missing = [name for name in INDEX_NAMES if name not in existing_idx]
    if missing:
        raise RuntimeError(
            f"202612070007 post_check 未收敛：{_TABLE} 缺索引 {missing}"
            "（不盖章，下次启动重试）")
    log.info(f"202612070007 post_check 通过：{_TABLE} 表与 2 索引在位")
    return list(INDEX_NAMES)


MIGRATION = {
    "version": "202612070007",
    "name": "ensure-issue-external-sync-table",
    "kind": "safe",
    "fn": ensure_issue_external_sync_table,
    "domains": ("runtime",),
    "post_check": _postcheck_issue_external_sync,
}