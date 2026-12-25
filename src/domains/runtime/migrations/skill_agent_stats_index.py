"""skill 按 agent_type 统计的查询索引（迁移 202612250005，Issue #7861）。

`GET /api/skills/agent-stats` 走 `SELECT agent_type, COUNT(*) FROM skill WHERE ... GROUP BY agent_type`，
无覆盖索引时全表扫描并在全局 db_lock 上排队。本迁移幂等补建复合索引，post_check 校验在位。
"""
from __future__ import annotations

VERSION = "202612250005"
TABLE = "skill"
INDEX_NAME = "idx_skill_agent_stats"


def ensure_skill_agent_stats_index() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(
            f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
            "ON skill(scope, owner_id, is_active, agent_type)")
        db.commit()
    log.info(f"{VERSION}: ensured index {INDEX_NAME} on {TABLE}")


def verify_skill_agent_stats_index() -> None:
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    rows = c.execute(f"PRAGMA index_list({TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    if INDEX_NAME not in names:
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{TABLE} 缺索引 {INDEX_NAME}（不盖章，下次启动重试）")


MIGRATION = {
    "version": VERSION,
    "name": "issue7861-skill-agent-stats-index",
    "kind": "safe",
    "fn": ensure_skill_agent_stats_index,
    "domains": ("runtime",),
    "post_check": verify_skill_agent_stats_index,
}