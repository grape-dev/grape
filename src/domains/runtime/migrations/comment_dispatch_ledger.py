"""issue_comment 派发账本建表（迁移 202612230003，Issue #4133）。

存量库（已盖 legacy stamp）启动只跑登记迁移，``_NEW_TABLES`` 不再执行；台账只进
老轨会让 ``claim_comment_dispatch`` 撞 ``no such table`` 后 fail-open，幂等静默失效
（#4088/#6880 同型）。这里把同一份幂等 DDL 注册为 kind=safe 迁移，连接走
``db_pair("runtime")``（三库拓扑落 ``<db_runtime>``）。失败抛出（不盖章、下次启动
重试），``post_check`` 探列通过才盖章。
"""
from __future__ import annotations

from src.domains.runtime.comment_dispatch_ledger import DDL, TABLE


def ensure_comment_dispatch_ledger_table() -> None:
    from src.domains.runtime.dispatch_ledger_store import ensure_table
    from src.kernel.config import log

    ensure_table(DDL)
    log.info(f"202612230003: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_comment_dispatch_ledger_table() -> None:
    """post_check：表在场且关键列存在才盖章。"""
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