"""空仓库 autopilot 任务的 `created_by` 一次性回填（Issue #7130）。

`created_by` 是后来补的列（`_ensure_column(..., "TEXT DEFAULT ''")`），补列前的存量行
没有创建者信息。有仓库的任务靠仓库归属仍可达；空 `repo_key` 的任务只认 `created_by`，
这些行因此对所有人不可见，而调度器仍按 cron 执行 —— 上线前已存在的任务会变成
「无主但继续跑」。本迁移把它们认领给平台的 autopilot 操作人，使其重新可见、可停用。

认领对象取**最早建过 autopilot 任务的用户**（非空 `repo_key`、非空 `created_by` 行里
`MIN(id)` 最小者）：平台最初的自动化工单操作人。库里连这样一个用户都没有时不再猜测，
改为停用这些无主任务，避免它们无归属地继续按 cron 执行。

迁移只改 `created_by` / `enabled`，不动任务内容；谓词只命中「空仓库且无创建者」的行，
重复执行零写。
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

TABLE = "autopilot_tasks"

#: 无主空仓库任务：没有仓库可比对归属，`created_by` 又缺失（补列前 / 补列的默认值）。
ORPHAN_WHERE = (
    "(repo_key IS NULL OR TRIM(repo_key)='') "
    "AND (created_by IS NULL OR created_by='' OR created_by='0')"
)


def count_orphans(cursor: Any) -> int:
    """当前无主空仓库任务行数（回填前后各量一次，作为迁移效果证据）。"""
    row = cursor.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE {ORPHAN_WHERE}").fetchone()
    return int(row[0] or 0) if row else 0


def _resolve_adopter(cursor: Any) -> str:
    """最早建过 autopilot 任务的操作人 uid；没有非空创建者的任务时返回空串。"""
    row = cursor.execute(
        "SELECT created_by FROM autopilot_tasks "
        "WHERE repo_key IS NOT NULL AND TRIM(repo_key)<>'' "
        "AND created_by IS NOT NULL AND created_by<>'' AND created_by<>'0' "
        "GROUP BY created_by ORDER BY MIN(id) ASC LIMIT 1"
    ).fetchone()
    return str(row[0]) if row and row[0] is not None else ""


def backfill_orphan_created_by(cursor: Any) -> tuple[int, int, int]:
    """回填无主空仓库任务的创建者。

    返回 ``(回填前行数, 回填后剩余行数, 停用行数)``：有可认领的操作人时把行归给他，
    否则停用这些任务（无主任务不能继续按 cron 执行）。
    """
    before = count_orphans(cursor)
    if before == 0:
        return 0, 0, 0
    adopter = _resolve_adopter(cursor)
    if adopter:
        cursor.execute(
            f"UPDATE {TABLE} SET created_by=? WHERE {ORPHAN_WHERE}", (adopter,))
        return before, count_orphans(cursor), 0
    cursor.execute(
        f"UPDATE {TABLE} SET enabled=0 WHERE {ORPHAN_WHERE}")
    return before, count_orphans(cursor), before


def run(conn: Any = None) -> tuple[int, int, int]:
    """迁移入口：只改 `autopilot_tasks`（mgmt 属主域），`conn` 缺省用进程主库。"""
    from src.api import db_setup as _ds

    target = _ds.db if conn is None else conn
    with _ds.db_lock:
        cursor = target.cursor()
        try:
            # 存量库可能还没补上 created_by 列；先走同一补列入口再回填。
            _ds._ensure_column(cursor, TABLE, "created_by", "TEXT DEFAULT ''")
            before, after, disabled = backfill_orphan_created_by(cursor)
            target.commit()
        finally:
            cursor.close()
    if before:
        log.info(
            f"Autopilot: orphan empty-repo tasks backfilled (Issue #7130): "
            f"before={before} remaining={after} disabled={disabled}")
    return before, after, disabled