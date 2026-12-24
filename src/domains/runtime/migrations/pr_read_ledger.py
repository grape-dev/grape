from __future__ import annotations

from typing import Any

VERSION = "202612190005"
TABLE = "grape_t_pr_read_ledger"


def ensure_pr_read_ledger_table() -> None:
    from src.domains.runtime.schema_ddl import _PR_READ_LEDGER_DDL
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_PR_READ_LEDGER_DDL)
        db.commit()
    log.info(f"{VERSION}: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_pr_read_ledger_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "pr_number", "caller_subject", "operation", "status",
              "fail_count", "last_status_code", "next_probe_at"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"{VERSION} post_check 通过：{TABLE} 在位")
