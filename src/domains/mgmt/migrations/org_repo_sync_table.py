from __future__ import annotations

TABLE = "grape_t_org_repo_sync"

REQUIRED_COLUMNS = (
    "org_id", "provider", "namespace_owner", "status", "reason_code", "reason",
    "fetched", "merged", "created", "pages", "truncated", "synced_at",
    "last_error", "updated_at",
)


def _ddl() -> str:
    from src.domains.mgmt.schema_ddl import _ORG_REPO_SYNC_DDL

    return _ORG_REPO_SYNC_DDL


def ensure_org_repo_sync_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(_ddl())
        db.commit()
    log.info(f"202612070002: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_org_repo_sync_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("mgmt")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    missing = set(REQUIRED_COLUMNS) - cols
    if missing:
        raise RuntimeError(
            f"202612070002 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612070002 post_check 通过：{TABLE} 在位")
