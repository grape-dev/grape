"""反馈→Issue 去重限流表 + user_feedback 两列（迁移 202611270005）。

背景（2026-11-27 事故）
------------------------
`feedback_issue_converter` 从 11-06 起因 parse_repo_key 三元组解包 bug 全量失败，
20 天反馈积压 8,600+ 行；11-26 23:46 发版修好后一次性补建，15 小时往
`grape-dev/grape-skills` 灌了 6,000+ 条 Issue（同一缺陷换措辞各建一条，例如
pre-push/distributed_locks 672 条、GRAPE_SESSION_TOKEN 524 条、jq 370 条）。
现有幂等只比“标题归一化全等”，5514/5606 条标题各不相同 → 去重形同虚设。

本迁移提供两样东西（配套 `src/api/feedback_defect_fp.py` 的确定性指纹）：

1. `feedback_issue_quota` 表：`(quota_key, window_start) → cnt`，实现
   「同缺陷 24h 内只建 1 条」+「同目标仓 24h 熔断上限」；窗口按自然日（CST）切，
   行保留 7 天后由转换器清理。
2. `user_feedback.defect_fp`：命中的缺陷指纹，供排障/统计（也用于跨窗口复用判断）；
   `user_feedback.conversion_state`：`throttled` = 同缺陷重复（24h 内已有单）被
   跳过，不再参与待转换队列（否则每轮都被重新扫到、日志刷屏）。仓级熔断不写这一列，
   行保持待转换、次日窗口滚过继续建。

归属：`user_feedback` 与 `feedback_issue_quota` 都归 mgmt
（configs/table_ownership.json）。非 owner 域只经 mgmt 公共接口（feedback_issue_quota_*）
访问，不经跨库视图，因此不登记 view 清单。

失败语义：补列/建表失败一律抛出（执行器约定「抛错=不盖章，下次启动重试」）；
post_check 断言表与两列都在位才盖章。幂等：CREATE TABLE IF NOT EXISTS +
`_ensure_column`，存量库重跑安全。
"""
from __future__ import annotations

TABLE = "user_feedback"
QUOTA_TABLE = "feedback_issue_quota"

#: 配额表：两端 SQLite/MySQL 都接受 VARCHAR 主键（TEXT 主键在 MySQL 非法）。
QUOTA_DDL = f"""
CREATE TABLE IF NOT EXISTS {QUOTA_TABLE} (
    quota_key    VARCHAR(191) NOT NULL,
    window_start VARCHAR(16)  NOT NULL DEFAULT '',
    cnt          INTEGER      NOT NULL DEFAULT 0,
    updated_at   VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (quota_key, window_start)
)
"""

#: user_feedback 新增两列（VARCHAR + DEFAULT 在 MySQL 侧可走 ALGORITHM=INSTANT）。
COLUMNS = (
    ("defect_fp", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("conversion_state", "VARCHAR(16) NOT NULL DEFAULT ''"),
)


def ensure_feedback_issue_quota(conn=None) -> None:
    """幂等补建配额表 + user_feedback 两列（仅 owner 库；重跑安全）。"""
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
    """后置校验：配额表 + user_feedback 两列都在位才盖章。"""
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