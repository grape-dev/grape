"""反馈→Issue 配额台账 + user_feedback 两列（迁移 202611270005）。

要解决的问题
------------
转换器原来的幂等只比「标题归一化全等」，同一缺陷换一种措辞就会被当成新问题
再建一条单；一旦出口故障导致反馈积压，恢复时会一次性补建出大量近似重复单。

本迁移提供配套台账（指纹算法在 `src/api/feedback_defect_fp.py`）：

1. `grape_t_feedback_issue_quota`：`(window_start, quota_key) → cnt`，承载
   「同缺陷每 24h 窗口只建 1 条」与「同目标仓每 24h 熔断上限」。窗口按自然日
   （UTC+8）切；早于保留期的行由转换器清理，保留期见 `FEEDBACK_ISSUE_QUOTA_KEEP_DAYS`。
2. `user_feedback.defect_fp`：命中的缺陷指纹，供排障/统计。
   `user_feedback.conversion_state`：`throttled` = 同缺陷重复被跳过，不再进待转换
   队列（否则每轮重扫、日志刷屏）。仓级熔断不写这一列，行保持待转换、次日继续。

归属：`user_feedback` 与 `grape_t_feedback_issue_quota` 都归 mgmt
（configs/table_ownership.json）。非 owner 域只经 mgmt 公共接口访问，不建跨库视图。

失败语义：DDL 失败一律抛出（执行器约定「抛错=不盖章，下次启动重试」）；
post_check 断言表与两列都在位才盖章。幂等：CREATE TABLE IF NOT EXISTS +
`_ensure_column`，存量库重跑安全。
"""
from __future__ import annotations

TABLE = "user_feedback"
QUOTA_TABLE = "grape_t_feedback_issue_quota"

#: 台账 DDL。主键顺序 (window_start, quota_key) 是有意的：清理只按最左列过滤，
#: 走前缀范围扫描而不是全表扫描（QA I3）；两个查询都等值匹配两列，顺序不影响。
#: VARCHAR 而非 TEXT：MySQL 主键不接受 TEXT 列。
QUOTA_DDL = f"""
CREATE TABLE IF NOT EXISTS {QUOTA_TABLE} (
    window_start VARCHAR(16)  NOT NULL DEFAULT '',
    quota_key    VARCHAR(191) NOT NULL,
    cnt          INTEGER      NOT NULL DEFAULT 0,
    updated_at   VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (window_start, quota_key)
)
"""

#: user_feedback 新增两列（VARCHAR + DEFAULT 在 MySQL 侧可走 ALGORITHM=INSTANT）。
COLUMNS = (
    ("defect_fp", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("conversion_state", "VARCHAR(16) NOT NULL DEFAULT ''"),
)


def ensure_feedback_issue_quota(conn=None) -> None:
    """幂等补建台账表 + user_feedback 两列（仅 owner 库；重跑安全）。"""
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
    """后置校验：台账表 + user_feedback 两列都在位才盖章。"""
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