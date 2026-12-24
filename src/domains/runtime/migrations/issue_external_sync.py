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
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        for idx in _INDEXES:
            try:
                c.execute(idx)
            except Exception as exc:
                log.warning(f"202612070007 建索引跳过: {exc}")
        db.commit()
    log.info(f"202612070007: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _postcheck_issue_external_sync(conn=None) -> list:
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
