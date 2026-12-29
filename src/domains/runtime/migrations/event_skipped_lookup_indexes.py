from __future__ import annotations

TABLE = "event_skipped"
TEXT_INDEX_PREFIX = 191

_INDEXES = (
    {
        "name": "idx_event_skipped_repo_issue_reason",
        "mysql": (
            "CREATE INDEX idx_event_skipped_repo_issue_reason "
            f"ON event_skipped(repo_key({TEXT_INDEX_PREFIX}), "
            f"issue_id({TEXT_INDEX_PREFIX}), reason({TEXT_INDEX_PREFIX}), id)"
        ),
        "sqlite": (
            "CREATE INDEX IF NOT EXISTS idx_event_skipped_repo_issue_reason "
            "ON event_skipped(repo_key, issue_id, reason, id)"
        ),
        "mysql_shape": (
            ("repo_key", TEXT_INDEX_PREFIX),
            ("issue_id", TEXT_INDEX_PREFIX),
            ("reason", TEXT_INDEX_PREFIX),
            ("id", None),
        ),
        "sqlite_shape": ("repo_key", "issue_id", "reason", "id"),
    },
    {
        "name": "idx_event_skipped_repo_issue_event_type",
        "mysql": (
            "CREATE INDEX idx_event_skipped_repo_issue_event_type "
            f"ON event_skipped(repo_key({TEXT_INDEX_PREFIX}), "
            f"issue_id({TEXT_INDEX_PREFIX}), "
            f"event_type({TEXT_INDEX_PREFIX}), id)"
        ),
        "sqlite": (
            "CREATE INDEX IF NOT EXISTS idx_event_skipped_repo_issue_event_type "
            "ON event_skipped(repo_key, issue_id, event_type, id)"
        ),
        "mysql_shape": (
            ("repo_key", TEXT_INDEX_PREFIX),
            ("issue_id", TEXT_INDEX_PREFIX),
            ("event_type", TEXT_INDEX_PREFIX),
            ("id", None),
        ),
        "sqlite_shape": ("repo_key", "issue_id", "event_type", "id"),
    },
)


def _mysql_index_shape(c, index_name: str):
    rows = c.execute(
        "SELECT COLUMN_NAME, SUB_PART FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? "
        "ORDER BY SEQ_IN_INDEX",
        (TABLE, index_name)).fetchall() or []
    return tuple(
        (r[0], int(r[1]) if r[1] is not None else None) for r in rows) or None


def _sqlite_index_present(c, index_name: str) -> bool:
    rows = c.execute(f"PRAGMA index_list('{TABLE}')").fetchall() or []
    return any(r[1] == index_name for r in rows)


def _sqlite_index_shape(c, index_name: str):
    rows = c.execute(f"PRAGMA index_info('{index_name}')").fetchall() or []
    return tuple(r[2] for r in rows) or None


def _existing_shape(c, spec: dict, is_mysql: bool):
    if is_mysql:
        return _mysql_index_shape(c, spec["name"])
    if not _sqlite_index_present(c, spec["name"]):
        return None
    return _sqlite_index_shape(c, spec["name"])


def _expected_shape(spec: dict, is_mysql: bool):
    return spec["mysql_shape"] if is_mysql else spec["sqlite_shape"]


def ensure_event_skipped_lookup_indexes() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(TABLE):
            log.info(f"[DDL_SKIP] `{TABLE}`: 归属 runtime，非本域跳过建索引")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    from src.kernel.session_manager import _is_mysql_backend
    is_mysql = _is_mysql_backend()
    with db_lock:
        c = db.cursor()
        for spec in _INDEXES:
            expected = _expected_shape(spec, is_mysql)
            shape = _existing_shape(c, spec, is_mysql)
            if shape is not None:
                if shape != expected:
                    raise RuntimeError(
                        f"索引 {spec['name']} 已存在但列/前缀不一致（拒绝复用）: "
                        f"actual={shape} expected={expected}")
                log.info(f"{spec['name']} 已在位，跳过（幂等）")
                continue
            try:
                c.execute(spec["mysql"] if is_mysql else spec["sqlite"])
            except Exception as e:
                if ("1061" in str(e) or "Duplicate key name" in str(e)
                        or "already exists" in str(e).lower()):
                    shape = _existing_shape(c, spec, is_mysql)
                    if shape != expected:
                        db.rollback()
                        raise RuntimeError(
                            f"索引 {spec['name']} 创建返回已存在但形状不一致: "
                            f"actual={shape} expected={expected}") from e
                    log.info(f"{spec['name']} 已存在（1061），视为建成")
                else:
                    db.rollback()
                    raise
        db.commit()
    verify_event_skipped_lookup_indexes()
    log.info("202612260002 event_skipped lookup indexes ready: "
             + ", ".join(spec["name"] for spec in _INDEXES))


def verify_event_skipped_lookup_indexes() -> None:
    from src.kernel.session_manager import _is_mysql_backend
    from src.kernel.session_manager import db as conn

    is_mysql = _is_mysql_backend()
    cur = conn.cursor()
    for spec in _INDEXES:
        expected = _expected_shape(spec, is_mysql)
        shape = _existing_shape(cur, spec, is_mysql)
        if shape is None:
            raise RuntimeError(
                f"索引 {spec['name']} 未在 {TABLE} 上建立（后置校验失败；"
                "不盖章，下次启动重试）")
        if shape != expected:
            raise RuntimeError(
                f"索引 {spec['name']} 列/前缀不符（后置校验失败；"
                f"不盖章，下次启动重试）: actual={shape} expected={expected}")


MIGRATION = {
    "version": "202612260002",
    "name": "event-skipped-lookup-indexes",
    "kind": "safe",
    "domains": ("runtime",),
    "fn": ensure_event_skipped_lookup_indexes,
    "post_check": verify_event_skipped_lookup_indexes,
}