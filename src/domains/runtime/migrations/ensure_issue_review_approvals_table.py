"""接管 review 二次批准台账（迁移 202611280001）。

B′ 要求 coding 接管的 review-pass 只创建 pending approval，必须用户级凭据批准。
表归 runtime 域；DDL 单一事实源在 `src/domains/runtime/review_approvals.py`。

存量库：本迁移执行 `CREATE TABLE IF NOT EXISTS`；新装库也可由 ensure_table 兜底。
失败必须抛出（不盖章，下次启动重试）；post_check 断言表可查询。
"""
from __future__ import annotations

from src.domains.runtime.review_approvals import DDL, TABLE


def _ensure() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        db.cursor().execute(DDL)
        db.commit()
    log.info(f"202611280001: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def _verify() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    try:
        db.cursor().execute(f"SELECT 1 FROM {TABLE} LIMIT 1")
    except Exception as e:  # noqa: BLE001 - 表不在位必须不盖章
        raise RuntimeError(f"202611280001 post_check 未收敛：{TABLE} 不可查询（{e}）") from e
    log.info(f"202611280001 post_check 通过：{TABLE} 可查询")


MIGRATION = {
    "version": "202611280001",
    "name": "ensure-issue-review-approvals-table",
    "kind": "safe",
    "fn": _ensure,
    "domains": ("runtime",),
    "post_check": _verify,
}