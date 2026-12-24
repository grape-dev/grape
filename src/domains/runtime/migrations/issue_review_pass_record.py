"""issue.review_pass_record：review-pass 可回读快照（迁移 202612210003，Issue #7074）。

review-pass 在 processing / 末节点归一分支只改 status，不落任何可回读字段，导致
`issues detail.review_point` 恒为空。本列存结构化 pass 快照（result/status/round/
head/evidence/waiver/at），与 review_points 正文同事务写入。

- 新装库由 ``runtime/schema_ddl._ISSUE_DDL`` 直接带列，本迁移只服务存量库。
- 非 owner 库的 issue 是跨库视图，跳过等 runtime owner 库收敛。
"""
from __future__ import annotations

from src.kernel.config import log

TABLE = "issue"
COLUMN = "review_pass_record"
COLUMN_DDL = "TEXT DEFAULT ''"


def add_review_pass_record_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202612210003: {TABLE} 在本库非基表，{COLUMN} 由 runtime owner 库补齐")
            return
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, force=True, strict=True)
        conn.commit()


def verify_review_pass_record_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            return
        if not ds._uc_has_column(c, TABLE, COLUMN):
            raise RuntimeError(
                f"202612210003 post_check 未收敛：缺列 {TABLE}.{COLUMN}（不盖章，下次启动重试）")
    log.info(f"202612210003 post_check 通过：{TABLE}.{COLUMN} 在列")
