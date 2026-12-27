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

_INDEX_LOOKUP = (
    f"CREATE INDEX IF NOT EXISTS idx_pr_review_dedupe_keys_lookup "
    f"ON {_TABLE}(repo_key, dedupe_hash, created_at)"
)
_INDEX_PRUNE = (
    f"CREATE INDEX IF NOT EXISTS idx_pr_review_dedupe_keys_created "
    f"ON {_TABLE}(created_at)"
)
_INDEX_EVENTS_A2A = (
    "CREATE INDEX IF NOT EXISTS idx_events_repo_issue_agent_status "
    "ON events(repo_key, issue_id, agent_type, status)"
)
_INDEX_EVENTS_CREATED = (
    "CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at)"
)

_BACKFILL_WINDOW_SECONDS = 600
_PAYLOAD_FIELD = "_pr_review_dedupe_keys"
_CLAIM_TOKEN_FIELD = "_pr_review_dedupe_claim_token"


def _utc_naive(raw) -> str:
    from datetime import datetime, timezone
    from src.kernel.time_utils import normalize_event_time

    iso = normalize_event_time(raw)
    try:
        return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"202612170003: skip backfill row, unparsable created_at={raw!r}: {e}")
        return ""


def _dedupe_hash(key: str) -> str:
    return hashlib.sha256(str(key or "").encode("utf-8")).hexdigest()


def _register_recent_keys(c) -> int:
    from src.kernel.time_utils import db_now_str

    cutoff = db_now_str(-_BACKFILL_WINDOW_SECONDS)
    try:
        rows = c.execute(
            "SELECT seq, repo_key, payload, created_at FROM events "
            "WHERE created_at >= ? ORDER BY seq ASC",
            (cutoff,)).fetchall()
    except Exception:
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
        _old_cols = {r[1] for r in c.execute(f"PRAGMA table_info({_TABLE})").fetchall() or []}
        if _old_cols and "dedupe_hash" not in _old_cols:
            c.execute(f"DROP TABLE {_TABLE}")
            db.commit()
        c.execute(_DDL)
        c.execute(_INDEX_LOOKUP)
        c.execute(_INDEX_PRUNE)
        c.execute(_INDEX_EVENTS_A2A)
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
