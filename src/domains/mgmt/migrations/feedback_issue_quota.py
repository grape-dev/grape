from __future__ import annotations

TABLE = "user_feedback"
QUOTA_TABLE = "grape_t_feedback_issue_quota"

QUOTA_DDL = f"""
CREATE TABLE IF NOT EXISTS {QUOTA_TABLE} (
    window_start VARCHAR(16)  NOT NULL DEFAULT '',
    quota_key    VARCHAR(191) NOT NULL,
    cnt          INTEGER      NOT NULL DEFAULT 0,
    updated_at   VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (window_start, quota_key)
)
"""

COLUMNS = (
    ("defect_fp", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("conversion_state", "VARCHAR(16) NOT NULL DEFAULT ''"),
)


def ensure_feedback_issue_quota(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），口径由 mgmt 库收敛")
        c.execute(QUOTA_DDL)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_feedback_issue_quota(conn=None) -> None:
    from src.domains.runtime.schema_probe import column_exists, relation_kind
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    if relation_kind(c, QUOTA_TABLE) is None:
        raise RuntimeError(
            f"202611270005 post_check 未收敛：{QUOTA_TABLE} 不存在（不盖章，下次启动重试）")
    missing = [col for col, _ in COLUMNS if not column_exists(c, TABLE, col)]
    if missing:
        raise RuntimeError(
            f"202611270005 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611270005 post_check 通过：{QUOTA_TABLE} + {TABLE}.defect_fp/conversion_state 在位")


MIGRATION = {
    "version": "202611270005",
    "name": "feedback-issue-dedupe-quota",
    "kind": "safe",
    "fn": ensure_feedback_issue_quota,
    "domains": ("mgmt",),
    "post_check": verify_feedback_issue_quota,
}
