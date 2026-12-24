from __future__ import annotations

TABLE = "grape_t_pr_note_dispatch"

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
    "    repo_key VARCHAR(255) NOT NULL,\n"
    "    pr_number VARCHAR(64) NOT NULL,\n"
    "    head_sha VARCHAR(80) NOT NULL,\n"
    "    note_id VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    agent_type VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    event_seq BIGINT NOT NULL DEFAULT 0,\n"
    "    created_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    UNIQUE (repo_key, pr_number, head_sha, note_id, agent_type)\n"
    ")"
)


def ensure_pr_note_dispatch_dedupe_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()
    log.info(f"202612170002: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_pr_note_dispatch_dedupe_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "pr_number", "head_sha", "note_id", "agent_type", "event_seq"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"202612170002 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612170002 post_check 通过：{TABLE} 在位")
