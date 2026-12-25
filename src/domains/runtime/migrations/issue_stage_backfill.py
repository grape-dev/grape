from __future__ import annotations

from src.kernel.agent_roles import ROLES, role_to_legacy

TABLE = "issue"
STAGE_COLUMN = "stage"

STAGE_COLUMN_DDL = "TEXT DEFAULT 'vod'"

STAGE_FALLBACK = "vod"

STAGE_WHITELIST = tuple(role_to_legacy(r) for r in ROLES) + ("done",)

BATCH_SIZE = 500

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
                _cur = c.execute(
                    f"UPDATE {TABLE} SET {STAGE_COLUMN}=? WHERE id=? AND ({DIRTY_WHERE})",
                    (_stage, _id))
                _fixed += int(getattr(_cur, "rowcount", 0) or 0)
            conn.commit()
            stats["backfilled"] += _fixed
            if _fixed == 0:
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