from __future__ import annotations

TABLE = "grape_t_a2a_dispatch_fingerprint"

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    repo_key VARCHAR(255) NOT NULL,\n"
    "    fingerprint VARCHAR(80) NOT NULL,\n"
    "    issue_id VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    agent_type VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    event_seq BIGINT NOT NULL DEFAULT 0,\n"
    "    status VARCHAR(32) NOT NULL DEFAULT 'claimed',\n"
    "    window_seconds INTEGER NOT NULL DEFAULT 120,\n"
    "    first_seen_at VARCHAR(40) NOT NULL DEFAULT '',\n"
    "    last_seen_at VARCHAR(40) NOT NULL DEFAULT '',\n"
    "    UNIQUE (repo_key, fingerprint)\n"
    ")"
)


def ensure_a2a_dispatch_fingerprint_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()
    log.info(f"202611280003: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_a2a_dispatch_fingerprint_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "fingerprint", "event_seq", "first_seen_at"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"202611280003 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611280003 post_check 通过：{TABLE} 在位")
