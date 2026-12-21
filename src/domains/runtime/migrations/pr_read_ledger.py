"""PR 读台账表（迁移 202612190001，Issue #7549）。

``grape_t_pr_read_ledger`` 按 ``(repo_key, pr_number, caller_subject, operation)``
记录 PR 详情/评论读路径的资源级永久失败（404/410）与退避：连续失败升级为
``pr_missing``，200 恢复删除该行。新装库由 ``db_setup._NEW_TABLES`` 建表；
存量库由本迁移幂等补建，连接走 ``db_pair("runtime")``。
"""
from __future__ import annotations

from typing import Any

VERSION = "202612190001"
TABLE = "grape_t_pr_read_ledger"


def ensure_pr_read_ledger_table() -> None:
    """幂等建表；失败抛出由迁移执行器不盖章重试。"""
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
    """post_check：表在场且关键列存在才盖章。"""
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