from __future__ import annotations

TABLE = "issue"
STAGE_COLUMN = "stage"

#: 与 ``db_setup._ensure_column(c, "issue", "stage", "TEXT DEFAULT 'vod'")`` 同口径。
#: 该 DEFAULT 只在**补列时**生效，存量行仍可为 NULL —— 这正是本迁移存在的原因。
STAGE_COLUMN_DDL = "TEXT DEFAULT 'vod'"

#: 归一兜底值（与 ``issues_center._query_tasks`` 出口的 ``_stage = "vod"`` 一致）。
STAGE_FALLBACK = "vod"

STAGE_WHITELIST = ("vod", "issue", "coding", "qa", "sre", "done")

#: 单批上限（spec：≤500/批；全表 1.8 万行，脏行仅十几行）。
BATCH_SIZE = 500

#: 批次数上限（防「一行都写不进去却永远命中 WHERE」导致的死循环）。
MAX_BATCHES = 1000

DIRTY_WHERE = "stage IS NULL OR TRIM(stage) = ''"


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），stage 回填由 runtime 库完成")


def _infer_stage(c, repo_key: str, issue_number) -> str:
    _num = str(issue_number if issue_number is not None else "").strip()
    if not _num:
        return ""
    row = c.execute(
        "SELECT agent_type FROM events WHERE repo_key=? AND issue_id IN (?,?) "
        "AND COALESCE(agent_type, '') <> '' ORDER BY seq DESC LIMIT 1",
        (repo_key or "", f"#{_num}", _num),
    ).fetchone()
    _agent = str((row[0] if row else "") or "").strip().lower()
    return _agent if _agent in STAGE_WHITELIST else ""


def backfill_empty_issue_stage(conn=None, batch_size: int = BATCH_SIZE) -> dict:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    conn = db if conn is None else conn
    _batch = max(1, int(batch_size))
    stats = {"scanned": 0, "backfilled": 0, "by_events": 0, "by_default": 0, "batches": 0}

    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        # 防御：极老库可能连 stage 列都没有（legacy 补列曾失败）。补列后存量行仍是
        # NULL（DEFAULT 只作用于新行），随后照常回填；列已在则零写入。
        ds._ensure_column(c, TABLE, STAGE_COLUMN, STAGE_COLUMN_DDL,
                          allow_copy=True, strict=True, raise_on_guard=True)
        conn.commit()

        while True:
            rows = c.execute(
                f"SELECT id, repo_key, issue_number FROM {TABLE} "
                f"WHERE {DIRTY_WHERE} ORDER BY id LIMIT {_batch}"
            ).fetchall()
            if not rows:
                break
            stats["batches"] += 1
            if stats["batches"] > MAX_BATCHES:
                raise RuntimeError(
                    f"issue.stage 回填超过 {MAX_BATCHES} 批仍未归零（脏行持续再生？），"
                    f"不盖章，下次启动重试")
            _fixed = 0
            for _id, _repo_key, _issue_number in rows:
                stats["scanned"] += 1
                _stage = _infer_stage(c, _repo_key, _issue_number)
                if _stage:
                    stats["by_events"] += 1
                else:
                    _stage = STAGE_FALLBACK
                    stats["by_default"] += 1
                # 双保险：仍只更新空值行，并发写入的真实阶段不被覆盖
                _cur = c.execute(
                    f"UPDATE {TABLE} SET {STAGE_COLUMN}=? WHERE id=? AND ({DIRTY_WHERE})",
                    (_stage, _id))
                _fixed += int(getattr(_cur, "rowcount", 0) or 0)
            conn.commit()
            stats["backfilled"] += _fixed
            if _fixed == 0:
                # 本批一行都没写进去（只读/并发写回）：退出，交给 post_check 判不等并重试
                log.warning(f"issue.stage 回填：本批 {len(rows)} 行零写入，提前退出等重试")
                break

    log.info(f"issue.stage 回填完成: {stats}")
    return stats


def count_empty_issue_stage(conn=None) -> int:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db

    conn = db if conn is None else conn
    c = conn.cursor()
    _assert_owner_base_table(c)
    row = c.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE {DIRTY_WHERE}").fetchone()
    return int((row[0] if row else 0) or 0)


def verify_issue_stage_backfilled(conn=None) -> None:
    from src.kernel.config import log

    _left = count_empty_issue_stage(conn)
    if _left:
        raise RuntimeError(
            f"202611250010 post_check 未收敛：issue.stage 空值仍有 {_left} 行"
            f"（不盖章，下次启动重试）")
    log.info("202611250010 post_check 通过：issue.stage 空值计数 = 0")


def migrate_issue_stage_backfill() -> None:
    backfill_empty_issue_stage()


MIGRATION = {
    "version": "202611250010",
    "name": "issue-stage-empty-backfill",
    "kind": "backfill",
    "fn": migrate_issue_stage_backfill,
    "domains": ("runtime",),
    "post_check": verify_issue_stage_backfilled,
}