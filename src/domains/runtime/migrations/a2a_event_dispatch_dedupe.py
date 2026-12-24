from __future__ import annotations

TABLE = "grape_t_a2a_event_dispatch"

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    repo_key VARCHAR(255) NOT NULL,\n"
    "    dispatch_key VARCHAR(96) NOT NULL,\n"
    "    pr_number VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    head_sha VARCHAR(80) NOT NULL DEFAULT '',\n"
    "    agent_type VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    event_seq BIGINT NOT NULL DEFAULT 0,\n"
    "    status VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    created_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    updated_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    UNIQUE (repo_key, dispatch_key)\n"
    ")"
)


def ensure_a2a_event_dispatch_dedupe_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()
    log.info(f"202612210005: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_a2a_event_dispatch_dedupe_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "dispatch_key", "pr_number", "head_sha",
              "agent_type", "event_seq", "status"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"202612210005 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612210005 post_check 通过：{TABLE} 在位")
