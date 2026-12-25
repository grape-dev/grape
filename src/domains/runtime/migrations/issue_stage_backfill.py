"""issue.stage 空值存量回填（登记式迁移 202611250010，kind=backfill）。

Issue #4356（与 #4354 同源）：生产 runtime 库 ``issue`` 表有 15 行 ``stage`` 为
NULL / 空白串（assignee/PR 订阅合成卡 + 早期建档窗口遗留）。这些行每次列表请求都在
``/mine``、``query_tasks`` 出口被归一成 ``vod`` 并逐行打 WARN（4 台主控合计
174~244 条/小时），既是日志噪音，也让「已推进的历史单」在看板上显示成 VOD 阶段。

为什么必须是一条**登记式** backfill 迁移
--------------------------------------
1. 存量库早已被 legacy-stamp 盖帽（``grape_t_schema_migrations`` 202610300001），
   启动只跑 ``register_migration`` 登记的增量迁移——回填写进冻结老轨
   ``_run_all_migrations()`` 里永远不会执行。
2. 回填要「不改非空行 + 分批 + 可重跑」，属于存量数据回填，不是 DDL，故
   ``kind="backfill"``（``MIGRATION_KINDS`` 受 ``tests/api/test_migration_track_guard.py`` 守卫）。
3. 必须带 ``post_check``：脏行计数不归零就不盖章，避免「数据没回填、版本号却盖死」
   之后永久跳过（#3648 口径）。

归属与失败语义
--------------
``issue`` / ``events`` 归 runtime（``configs/table_ownership.json``），SQL 住本域
``migrations`` 下（跨域守卫 P0-2：写在 ``src/api/db_setup.py`` 会新增 api→runtime
跨域引用，``tests/arch/test_foreign_table_refs.py`` 棘轮必红）；``db_setup.py`` 只做
``register_migration`` 接线。非 owner 域（三库下只看到跨库只读视图）抛
``_NonOwnerObject``，执行器「跳过且不盖章」，由 runtime 库收敛。
异常一律抛出（禁止 try/except 吞掉）：``fn`` 抛错 = 不盖章 = 下次启动重试。

回填口径
--------
- ``WHERE stage IS NULL OR TRIM(stage) = ''`` —— 非空 stage 行一行不改；
  UPDATE 再带一遍同一条件（双保险：并发写入真实阶段的行程不会被覆盖）。
- 默认 ``vod``；能从 ``events`` 推断真实阶段时按真实阶段回填：取该
  ``(repo_key, issue_number)`` 最新 ``seq`` 且 ``agent_type`` 非空的一行，
  仅当它属于 ``STAGE_WHITELIST`` 才采用，其余（空/未知 agent/合成卡 #0）一律 ``vod``。
- 分批 ≤500 行/批提交，回填后不再命中 WHERE，天然幂等。
"""
from __future__ import annotations

from src.kernel.agent_roles import ROLES, role_to_legacy

TABLE = "issue"
STAGE_COLUMN = "stage"

#: 与 ``db_setup._ensure_column(c, "issue", "stage", "TEXT DEFAULT 'vod'")`` 同口径。
#: 该 DEFAULT 只在**补列时**生效，存量行仍可为 NULL —— 这正是本迁移存在的原因。
STAGE_COLUMN_DDL = "TEXT DEFAULT 'vod'"

#: 归一兜底值（与 ``issues_center._query_tasks`` 出口的 ``_stage = "vod"`` 一致）。
STAGE_FALLBACK = "vod"

#: 允许从 events.agent_type 推断的阶段白名单（流水线阶段语义，勿扩大）。
STAGE_WHITELIST = tuple(role_to_legacy(r) for r in ROLES) + ("done",)

#: 单批上限（spec：≤500/批；全表 1.8 万行，脏行仅十几行）。
BATCH_SIZE = 500

#: 批次数上限（防「一行都写不进去却永远命中 WHERE」导致的死循环）。
MAX_BATCHES = 1000

#: 脏行判据（SELECT / UPDATE / post_check 三处共用，禁止各写一份）。
DIRTY_WHERE = "stage IS NULL OR TRIM(stage) = ''"


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 是跨库只读视图）→ 跳过不盖章，由 runtime 库收敛。"""
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），stage 回填由 runtime 库完成")


def _infer_stage(c, repo_key: str, issue_number) -> str:
    """按 events 最新 agent_type 推断真实阶段；不可判定返回空串（调用方回退 vod）。

    只读白名单内的 agent_type：历史的 ``unknown`` / 合成卡的 ``synthetic`` /
    空值都不采用，避免把「推断不出来」写成一个看似真实的阶段。
    """
    _num = str(issue_number if issue_number is not None else "").strip()
    if not _num:
        return ""
    # events.issue_id 两种存量形态并存（'#379' 与 '379'），两条都查
    row = c.execute(
        "SELECT agent_type FROM events WHERE repo_key=? AND issue_id IN (?,?) "
        "AND COALESCE(agent_type, '') <> '' ORDER BY seq DESC LIMIT 1",
        (repo_key or "", f"#{_num}", _num),
    ).fetchone()
    _agent = str((row[0] if row else "") or "").strip().lower()
    return _agent if _agent in STAGE_WHITELIST else ""


def backfill_empty_issue_stage(conn=None, batch_size: int = BATCH_SIZE) -> dict:
    """把 ``issue.stage`` 为 NULL/空白的行回填为真实阶段或 ``vod``（幂等、分批、抛出）。

    返回统计（写日志 + 供单测断言）：
    ``{scanned, backfilled, by_events, by_default, batches}``。
    """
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
    """当前 ``issue.stage`` 为 NULL/空白的行数（post_check 与运维抽查共用）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db

    conn = db if conn is None else conn
    c = conn.cursor()
    _assert_owner_base_table(c)
    row = c.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE {DIRTY_WHERE}").fetchone()
    return int((row[0] if row else 0) or 0)


def verify_issue_stage_backfilled(conn=None) -> None:
    """post_check：脏行计数 = 0 才盖章；否则抛错（不盖章，下次启动重试）。"""
    from src.kernel.config import log

    _left = count_empty_issue_stage(conn)
    if _left:
        raise RuntimeError(
            f"202611250010 post_check 未收敛：issue.stage 空值仍有 {_left} 行"
            f"（不盖章，下次启动重试）")
    log.info("202611250010 post_check 通过：issue.stage 空值计数 = 0")


def migrate_issue_stage_backfill() -> None:
    """注册给 ``register_migration(fn=...)`` 的零参薄函数（执行器约定 fn 无参）。"""
    backfill_empty_issue_stage()


MIGRATION = {
    "version": "202611250010",
    "name": "issue-stage-empty-backfill",
    "kind": "backfill",
    "fn": migrate_issue_stage_backfill,
    "domains": ("runtime",),
    "post_check": verify_issue_stage_backfilled,
}