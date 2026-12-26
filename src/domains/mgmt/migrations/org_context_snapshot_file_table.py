from __future__ import annotations

TABLE = "grape_t_org_context_snapshot_file"

REQUIRED_COLUMNS = (
    "snapshot_id", "rel", "section", "size", "hash", "content", "created_at",
)


def _ddl() -> str:
    from src.domains.mgmt.schema_ddl import _ORG_CONTEXT_SNAPSHOT_FILE_DDL

    return _ORG_CONTEXT_SNAPSHOT_FILE_DDL


def ensure_org_context_snapshot_file_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(_ddl())
        db.commit()
    log.info(f"202612170004: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_org_context_snapshot_file_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("mgmt")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    missing = set(REQUIRED_COLUMNS) - cols
    if missing:
        raise RuntimeError(
            f"202612170004 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612170004 post_check 通过：{TABLE} 在位")
