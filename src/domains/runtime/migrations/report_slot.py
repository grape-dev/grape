from __future__ import annotations

TABLE = "grape_t_report_slot"

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    repo_key VARCHAR(255) NOT NULL,\n"
    "    slot_key VARCHAR(96) NOT NULL,\n"
    "    comment_scope VARCHAR(16) NOT NULL DEFAULT '',\n"
    "    target_number VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    comment_id VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    status VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    created_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    updated_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    UNIQUE (repo_key, slot_key)\n"
    ")"
)


def ensure_report_slot_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()
    log.info(f"202612220002: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_report_slot_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "slot_key", "comment_id", "status", "target_number"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"202612220002 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612220002 post_check 通过：{TABLE} 在位")
