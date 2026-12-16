"""PR 审查去重账本表（迁移 202612170002，Issue #7083）。

去重键此前内嵌在 ``events.payload._pr_review_dedupe_keys``，查询按
``payload LIKE '%key%'`` 前导通配扫至 200 行、再逐行 ``json.loads`` 精确比对
（Issue #4385）。每条 PR 事件都触发一次全表式扫描。本迁移把它迁出为独立表
``grape_t_pr_review_dedupe_keys``（``(repo_key, dedupe_key)`` 主键 + 时间窗索引），
查询退化为等值 + 范围命中。

存量回填只覆盖**仍可能被查询命中的近窗口**（去重窗口上限 600s）：窗口外的
历史键永远不会被读到，无需回填。events 表结构不改，旧 payload 键保留。

同时补 ``events(repo_key, issue_id, agent_type, status)`` 复合索引，供 A2A 去重 /
status 查询按 issue+agent+活跃态收敛。

存量库（已盖 legacy-stamp，启动不跑 ``_create_tables()``）也必须建表建索引，
故注册 ``register_migration(kind="safe", domains=("runtime",))``（Issue #4088 /
#785 / #995 判例）。连接走 ``db_pair("runtime")``，失败必须抛出（不盖章，下次
启动重试）。
"""
from __future__ import annotations

import json

_TABLE = "grape_t_pr_review_dedupe_keys"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    repo_key    TEXT NOT NULL,\n"
    "    dedupe_key  TEXT NOT NULL,\n"
    "    event_seq   INTEGER NOT NULL DEFAULT 0,\n"
    "    claim_token VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    created_at  TEXT NOT NULL,\n"
    "    PRIMARY KEY (repo_key, dedupe_key)\n"
    ")"
)

# 时间窗过滤（repo_key 等值 + created_at 范围）。
_INDEX_WINDOW = (
    f"CREATE INDEX IF NOT EXISTS idx_pr_review_dedupe_keys_created "
    f"ON {_TABLE}(repo_key, created_at)"
)
# A2A 去重 / status 查询：issue+agent+活跃态收敛，替代单列索引回表过滤。
_INDEX_EVENTS_A2A = (
    "CREATE INDEX IF NOT EXISTS idx_events_repo_issue_agent_status "
    "ON events(repo_key, issue_id, agent_type, status)"
)

# 去重窗口上限（PR_REVIEW_DEDUPE_WINDOW_SECONDS 的 ceiling），回填边界与之一致。
_BACKFILL_WINDOW_SECONDS = 600
_PAYLOAD_FIELD = "_pr_review_dedupe_keys"
_CLAIM_TOKEN_FIELD = "_pr_review_dedupe_claim_token"


def _utc_naive(raw) -> str:
    """把 events.created_at 的存储墙钟归一为账本表口径的 UTC naive 字符串。

    账本表 created_at 由事件写入侧以 UTC naive 写入（_utc_now_str），查询 cutoff
    同样是 UTC naive；而 events.created_at 在 MySQL 下是 CST 墙钟（见
    src/kernel/time_utils.py）。回填原样搬运会让 MySQL 下这些行在 UTC cutoff 下
    多算约 8h，偏离查询窗口。normalize_event_time 按后端语义补时区后转 UTC。

    返回 ``YYYY-MM-DD HH:MM:SS`` 无时区形态；解析失败记 warning 并返回空串，
    由调用方跳过该行——原样返回会让带 ``T``/时区的字符串与 UTC cutoff 不同形，
    该行反而恒落窗口内。
    """
    from datetime import datetime, timezone
    from src.kernel.time_utils import normalize_event_time

    iso = normalize_event_time(raw)
    try:
        return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:  # noqa: BLE001 - 解析失败按无效时间跳过，不写错形值
        from src.kernel.config import log
        log.warning(f"202612170002: skip backfill row, unparsable created_at={raw!r}: {e}")
        return ""


def _register_recent_keys(c) -> int:
    """把近窗口 events payload 里的去重键回填进新表（同键取最新事件行）。

    只扫时间窗内的行（数量受窗口约束），不触碰更早的历史。cutoff 用
    db_now_str 按存储层口径生成，与 events.created_at（MySQL=CST 墙钟 /
    SQLite=UTC）对齐；写入前再把 created_at 归一到 UTC naive，与账本表/查询
    cutoff 同形，无法归一的行跳过（不写错形值）。同键按 seq 升序覆盖，终表保留
    窗口内最新登记事件的 seq / claim_token，与旧查询 ``ORDER BY seq DESC``
    取最新命中的口径一致。
    """
    from src.kernel.time_utils import db_now_str

    cutoff = db_now_str(-_BACKFILL_WINDOW_SECONDS)
    try:
        rows = c.execute(
            "SELECT seq, repo_key, payload, created_at FROM events "
            "WHERE created_at >= ? ORDER BY seq ASC",
            (cutoff,)).fetchall()
    except Exception:
        # events 尚未建（理论上前置建表已保证）时不阻断建表本身。
        return 0
    registered = 0
    for seq, repo_key, raw_payload, created_at in rows or []:
        if not raw_payload:
            continue
        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        keys = payload.get(_PAYLOAD_FIELD)
        if not isinstance(keys, dict) or not keys:
            continue
        token = str(payload.get(_CLAIM_TOKEN_FIELD) or "")
        created_at_utc = _utc_naive(created_at)
        if not created_at_utc:
            continue
        for key in {str(v) for v in keys.values() if str(v or "")}:
            c.execute(
                f"INSERT INTO {_TABLE} (repo_key, dedupe_key, event_seq, claim_token, created_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(repo_key, dedupe_key) DO UPDATE SET "
                "event_seq=excluded.event_seq, claim_token=excluded.claim_token, "
                "created_at=excluded.created_at",
                (repo_key, key, int(seq), token, created_at_utc))
            registered += 1
    return registered


def _ensure_pr_review_dedupe_keys_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(_DDL)
        c.execute(_INDEX_WINDOW)
        c.execute(_INDEX_EVENTS_A2A)
        _registered = _register_recent_keys(c)
        db.commit()
    log.info(f"202612170002: ensured {_TABLE} + window index + events a2a index "
             f"(backfilled {_registered} recent keys)")


def _verify_pr_review_dedupe_keys_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"202612170002 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    _indexes = {r[1] for r in c.execute(f"PRAGMA index_list({_TABLE})").fetchall() or []}
    if "idx_pr_review_dedupe_keys_created" not in _indexes:
        raise RuntimeError(
            f"202612170002 post_check 未收敛：{_TABLE} 缺时间窗索引 idx_pr_review_dedupe_keys_created")
    _event_indexes = {r[1] for r in c.execute("PRAGMA index_list(events)").fetchall() or []}
    if "idx_events_repo_issue_agent_status" not in _event_indexes:
        raise RuntimeError(
            "202612170002 post_check 未收敛：events 缺 idx_events_repo_issue_agent_status")
    log.info(f"202612170002 post_check 通过：{_TABLE} 与索引在位")


MIGRATION = {
    "version": "202612170002",
    "name": "ensure-pr-review-dedupe-keys-table",
    "kind": "safe",
    "fn": _ensure_pr_review_dedupe_keys_table,
    "domains": ("runtime",),
    "post_check": _verify_pr_review_dedupe_keys_table,
}
