from __future__ import annotations

from src.domains.runtime.comment_dispatch_ledger import DDL, TABLE


def ensure_comment_dispatch_ledger_table() -> None:
    from src.domains.runtime.dispatch_ledger_store import ensure_table
    from src.kernel.config import log

    ensure_table(DDL)
    log.info(f"202612230003: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_comment_dispatch_ledger_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
    needed = {"repo_key", "issue_id", "agent_type", "comment_id", "source_comment_id",
              "stale_by_comment_id", "comment_ts", "author", "chain_terminal",
              "decision", "event_seq"}
    missing = needed - cols
    if missing:
        raise RuntimeError(
            f"202612230003 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612230003 post_check 通过：{TABLE} 在位")
