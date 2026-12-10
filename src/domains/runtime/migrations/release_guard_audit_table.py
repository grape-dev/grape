from __future__ import annotations

_TABLE = "grape_t_release_guard_cross_issue_audit"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id VARCHAR(64) PRIMARY KEY,
    session_key VARCHAR(255) DEFAULT '',
    task_issue VARCHAR(32) DEFAULT '',
    target_issue VARCHAR(32) DEFAULT '',
    operation VARCHAR(128) DEFAULT '',
    repo_key VARCHAR(255) DEFAULT '',
    source_repo_key VARCHAR(255) DEFAULT '',
    target_repo_key VARCHAR(255) DEFAULT '',
    created_at VARCHAR(32) DEFAULT ''
)
"""

_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS idx_release_guard_audit_created ON {_TABLE}(created_at)",
    f"CREATE INDEX IF NOT EXISTS idx_release_guard_audit_repo ON {_TABLE}(repo_key)",
    f"CREATE INDEX IF NOT EXISTS idx_release_guard_audit_target ON {_TABLE}(target_issue)",
)

INDEX_NAMES = (
    "idx_release_guard_audit_created",
    "idx_release_guard_audit_repo",
    "idx_release_guard_audit_target",
)

_COLUMNS = ("id", "session_key", "task_issue", "target_issue", "operation",
            "repo_key", "created_at")


def ensure_release_guard_audit_table() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(_TABLE):
            log.info(f"[DDL_SKIP] `{_TABLE}`: 归属 runtime，非本域跳过建表")
            return
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

    with db_lock:
        c = db.cursor()
        c.execute(_DDL)
        for idx in _INDEXES:
            try:
                c.execute(idx)
            except Exception as exc:  # noqa: BLE001 - 索引名冲突等不影响建表
                log.warning(f"202611260005 建索引跳过: {exc}")
        db.commit()
    log.info(f"202611260005 {_TABLE} 已在 owner 域（runtime）就位")


def _postcheck_release_guard_audit(conn=None) -> list:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    cur = conn.cursor()
    rows = cur.execute(f"PRAGMA table_info({_TABLE})").fetchall()
    if not rows:
        raise RuntimeError(
            f"202611260005 post_check 未收敛：{_TABLE} 表不存在"
            "（不盖章，下次启动重试）")
    existing = {r[1] for r in rows}
    missing_cols = [c for c in _COLUMNS if c not in existing]
    if missing_cols:
        raise RuntimeError(
            f"202611260005 post_check 未收敛：{_TABLE} 缺列 {missing_cols}")
    existing_idx = {r[1] for r in cur.execute(f"PRAGMA index_list({_TABLE})").fetchall()}
    missing = [name for name in INDEX_NAMES if name not in existing_idx]
    if missing:
        raise RuntimeError(
            f"202611260005 post_check 未收敛：{_TABLE} 缺索引 {missing}"
            "（不盖章，下次启动重试）")
    log.info(f"202611260005 post_check 通过：{_TABLE} 表与 3 索引在位")
    return list(INDEX_NAMES)


MIGRATION = {
    "version": "202611260005",
    "name": "ensure-release-guard-cross-issue-audit",
    "kind": "safe",
    "fn": ensure_release_guard_audit_table,
    "domains": ("runtime",),
    "post_check": _postcheck_release_guard_audit,
}