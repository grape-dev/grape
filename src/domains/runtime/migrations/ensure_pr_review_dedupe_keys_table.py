"""PR 审查去重账本表（迁移 202612170003，Issue #7083）。

去重键此前内嵌在 ``events.payload._pr_review_dedupe_keys``，查询按
``payload LIKE '%key%'`` 前导通配扫至 200 行、再逐行 ``json.loads`` 精确比对
（Issue #4385）。每条 PR 事件都触发一次全表式扫描。本迁移把它迁出为独立表
``grape_t_pr_review_dedupe_keys``，查询退化为等值 + 范围命中。

账本保留**事件粒度**：主键为 ``(repo_key, dedupe_hash, event_seq)``。闸门把一个
webhook 命中的全部场景键写进共享 payload，多场景 fan-out 事件继承同一 payload，
故同一键会被多个事件登记；只有保留每个事件各一行，查询才能恢复旧实现「同键任一
事件活跃/已完成即阻断」，避免「只留最新一行」把较早 running 事件丢掉而重复派发。
``dedupe_hash`` 是键的 SHA-256（定长），规避 MySQL 侧复合主键 TEXT→VARCHAR(191)
截断；原始键保留在 ``dedupe_key`` 供排障。

存量回填只覆盖**仍可能被查询命中的近窗口**（去重窗口上限 600s）：窗口外的
历史键永远不会被读到，无需回填。``events`` 行结构不改，旧 payload 键保留；
为回填的 ``created_at`` 范围扫描补 ``events(created_at)`` 索引，避免持锁全表扫描。

同时补 ``events(repo_key, issue_id, agent_type, status)`` 复合索引，供 A2A 去重 /
status 查询按 issue+agent+活跃态收敛。

存量库（已盖 legacy-stamp，启动不跑 ``_create_tables()``）也必须建表建索引，
故注册 ``register_migration(kind="safe", domains=("runtime",))``（Issue #4088 /
#785 / #995 判例）。连接走 ``db_pair("runtime")``，失败必须抛出（不盖章，下次
启动重试）。
"""
from __future__ import annotations

import hashlib
import json

_TABLE = "grape_t_pr_review_dedupe_keys"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    repo_key    TEXT NOT NULL,\n"
    "    dedupe_hash VARCHAR(64) NOT NULL,\n"
    "    dedupe_key  TEXT NOT NULL DEFAULT '',\n"
    "    event_seq   INTEGER NOT NULL DEFAULT 0,\n"
    "    claim_token VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    created_at  TEXT NOT NULL,\n"
    "    PRIMARY KEY (repo_key, dedupe_hash, event_seq)\n"
    ")"
)

# 判重查询：repo_key 等值 + 键哈希等值 + created_at 范围。
_INDEX_LOOKUP = (
    f"CREATE INDEX IF NOT EXISTS idx_pr_review_dedupe_keys_lookup "
    f"ON {_TABLE}(repo_key, dedupe_hash, created_at)"
)
# 窗口外清理（全局 created_at 范围；purge_stale_pr_review_dedupe_keys 使用）。
_INDEX_PRUNE = (
    f"CREATE INDEX IF NOT EXISTS idx_pr_review_dedupe_keys_created "
    f"ON {_TABLE}(created_at)"
)
# A2A 去重 / status 查询：issue+agent+活跃态收敛，替代单列索引回表过滤。
_INDEX_EVENTS_A2A = (
    "CREATE INDEX IF NOT EXISTS idx_events_repo_issue_agent_status "
    "ON events(repo_key, issue_id, agent_type, status)"
)
# 回填 created_at 范围扫描：events 此前无 created_at 索引，启动期会全表扫描。
_INDEX_EVENTS_CREATED = (
    "CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at)"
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
        log.warning(f"202612170003: skip backfill row, unparsable created_at={raw!r}: {e}")
        return ""


def _dedupe_hash(key: str) -> str:
    """去重键的定长主键（SHA-256），与 event_store 登记侧同源公式。"""
    return hashlib.sha256(str(key or "").encode("utf-8")).hexdigest()


def _register_recent_keys(c) -> int:
    """把近窗口 events payload 里的去重键回填进新表（逐事件一行）。

    只扫时间窗内的行（数量受窗口约束），不触碰更早的历史。cutoff 用
    db_now_str 按存储层口径生成，与 events.created_at（MySQL=CST 墙钟 /
    SQLite=UTC）对齐；写入前再把 created_at 归一到 UTC naive，与账本表/查询
    cutoff 同形，无法归一的行跳过（不写错形值）。主键含 seq，每个事件各保留一行，
    供查询恢复「同键任一活跃/完成即阻断」；同一 (键, 事件) 重入幂等。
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
                f"INSERT INTO {_TABLE} "
                "(repo_key, dedupe_hash, dedupe_key, event_seq, claim_token, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(repo_key, dedupe_hash, event_seq) DO UPDATE SET "
                "dedupe_key=excluded.dedupe_key, claim_token=excluded.claim_token, "
                "created_at=excluded.created_at",
                (repo_key, _dedupe_hash(key), key, int(seq), token, created_at_utc))
            registered += 1
    return registered


def _ensure_pr_review_dedupe_keys_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        # 早期版本用 (repo_key, dedupe_key) 主键建过同名表；主键无法跨方言原地改。
        # 账本是窗口内派生缓存（返回即从 events 重建），检测到旧形态就重建。
        _old_cols = {r[1] for r in c.execute(f"PRAGMA table_info({_TABLE})").fetchall() or []}
        if _old_cols and "dedupe_hash" not in _old_cols:
            c.execute(f"DROP TABLE {_TABLE}")
            db.commit()
        c.execute(_DDL)
        c.execute(_INDEX_LOOKUP)
        c.execute(_INDEX_PRUNE)
        c.execute(_INDEX_EVENTS_A2A)
        # 回填的 created_at 范围扫描必须先有索引，否则持 runtime 锁全表扫 events。
        c.execute(_INDEX_EVENTS_CREATED)
        _registered = _register_recent_keys(c)
        db.commit()
    log.info(f"202612170003: ensured {_TABLE} + lookup/prune index + events a2a/created index "
             f"(backfilled {_registered} recent keys)")


def _verify_pr_review_dedupe_keys_table() -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    c = db.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"202612170003 post_check 未收敛：{_TABLE} 不在库（不盖章，下次启动重试）")
    _cols = {r[1] for r in c.execute(f"PRAGMA table_info({_TABLE})").fetchall() or []}
    for _col in ("dedupe_hash", "event_seq"):
        if _col not in _cols:
            raise RuntimeError(
                f"202612170003 post_check 未收敛：{_TABLE} 缺列 {_col}（旧表形态未重建）")
    _indexes = {r[1] for r in c.execute(f"PRAGMA index_list({_TABLE})").fetchall() or []}
    for _idx in ("idx_pr_review_dedupe_keys_lookup", "idx_pr_review_dedupe_keys_created"):
        if _idx not in _indexes:
            raise RuntimeError(
                f"202612170003 post_check 未收敛：{_TABLE} 缺索引 {_idx}")
    _event_indexes = {r[1] for r in c.execute("PRAGMA index_list(events)").fetchall() or []}
    for _idx in ("idx_events_repo_issue_agent_status", "idx_events_created_at"):
        if _idx not in _event_indexes:
            raise RuntimeError(
                f"202612170003 post_check 未收敛：events 缺 {_idx}")
    log.info(f"202612170003 post_check 通过：{_TABLE} 与索引在位")


MIGRATION = {
    "version": "202612170003",
    "name": "ensure-pr-review-dedupe-keys-table",
    "kind": "safe",
    "fn": _ensure_pr_review_dedupe_keys_table,
    "domains": ("runtime",),
    "post_check": _verify_pr_review_dedupe_keys_table,
}
