"""PR 审查 fan-out 去重守卫表（迁移 202611260014，Issue #4385）。

架构闸 BLOCKED 判例（Issue #4088 / #785 / #995 同型）：新表只加进冻结老轨
``_NEW_TABLES`` 对存量库无效——存量库（已盖 legacy-stamp）启动完全不跑
``_create_tables()``，表永不创建；调用侧 ``claim_pr_review_dedupe_guard``
对 ``no such table`` 类异常 fail-open → #4385 去重守卫在生产静默失效。

本迁移把同一份 DDL（``CREATE TABLE IF NOT EXISTS``，幂等）注册进
``register_migration(kind="safe", domains=("runtime",))``：

- 表归 runtime 域（``configs/table_ownership.json`` owner=runtime），三库拓扑
  下建在 ``<db_runtime>``、由 runtime 域进程（event/worker owner=runtime）执行
  ——迁移域集合只有 mgmt/runtime/insight（``_MIGRATION_DOMAINS``），登记
  ``("api",)`` 在任何进程都不匹配（架构闸 B-1′ 判例）；连接走
  ``db_pair("runtime")``（与 ``agent_run_columns`` 同范本，三库模式落到
  runtime 库、单库模式落到进程默认库）；
- 全新库首跑已有 ``_NEW_TABLES`` 建过表，``IF NOT EXISTS`` 重跑零写入；
- 失败必须抛出（不盖章、下次启动重试，Issue #995 口径）。

``post_check`` 断言表在场才盖章。
"""
from __future__ import annotations

_TABLE = "grape_t_pr_review_dedupe_guard"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    repo_key    TEXT NOT NULL,\n"
    "    dedupe_hash VARCHAR(64) NOT NULL,\n"
    "    dedupe_key  TEXT NOT NULL DEFAULT '',\n"
    "    claim_token VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    created_at  TEXT NOT NULL DEFAULT (datetime('now')),\n"
    "    PRIMARY KEY (repo_key, dedupe_hash)\n"
    ")"
)


def _ensure_pr_review_dedupe_guard_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        db.commit()
    log.info(f"202611260014: ensured {_TABLE} (CREATE TABLE IF NOT EXISTS)")


def _verify_pr_review_dedupe_guard_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?",
              (_TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"202611260014 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    log.info(f"202611260014 post_check 通过：{_TABLE} 在位")


MIGRATION = {
    "version": "202611260014",
    "name": "ensure-pr-review-dedupe-guard-table",
    "kind": "safe",
    "fn": _ensure_pr_review_dedupe_guard_table,
    "domains": ("runtime",),
    "post_check": _verify_pr_review_dedupe_guard_table,
}
