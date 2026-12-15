
from __future__ import annotations

from src.kernel.config import log


class SchemaError(Exception):
    pass


class TransientError(Exception):
    pass


# 归 runtime 的沙箱表（唯一一张）。其余 6 张在 mgmt。
_CLOUD_SANDBOXES_DDL = """CREATE TABLE IF NOT EXISTS grape_t_cloud_sandboxes (
    id TEXT PRIMARY KEY,
    issue_id VARCHAR(255) NOT NULL,
    repo_key VARCHAR(255) NOT NULL,
    sandbox_id VARCHAR(255) NOT NULL,
    provider VARCHAR(64) NOT NULL DEFAULT '',
    status VARCHAR(32) NOT NULL DEFAULT 'creating',
    endpoint TEXT,
    created_at VARCHAR(32) NOT NULL DEFAULT '',
    updated_at VARCHAR(32) NOT NULL DEFAULT '',
    released_at VARCHAR(32) DEFAULT NULL,
    meta_json TEXT
)"""


def ensure_sandbox_tables() -> None:
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own

        if _own.should_skip("grape_t_cloud_sandboxes"):
            log.info("[DDL_SKIP] `grape_t_cloud_sandboxes`: 归属已变更，非本域跳过建表")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建表: {_e}")

    try:
        with db_lock:
            db.executescript(_CLOUD_SANDBOXES_DDL + ";")
            db.commit()
    except Exception as e:
        msg = str(e).lower()
        if any(k in msg for k in ("conflict", "permission", "denied", "readonly", "syntax")):
            raise SchemaError(f"cloud_sandboxes DDL failed: {e}") from e
        raise TransientError(f"cloud_sandboxes DDL transient: {e}") from e


def verify_sandbox_tables() -> list[str]:
    from src.kernel.session_manager import db, db_lock

    missing: list[str] = []
    with db_lock:
        try:
            cur = db.cursor()
            cur.execute("SELECT 1 FROM grape_t_cloud_sandboxes LIMIT 1")
            cur.fetchall()
        except Exception:
            missing.append("grape_t_cloud_sandboxes")
    return missing