from __future__ import annotations

import json

from src.kernel.config import log

VERSION = "202612220001"
NAME = "issue7715-events-pr-number-ledger"
TABLE = "events"
COLUMN = "pr_number"
COLUMN_DDL = "VARCHAR(32) DEFAULT ''"
_PR_NUMBER_MAX_LEN = int(COLUMN_DDL.split("VARCHAR(", 1)[1].split(")", 1)[0])
_BACKFILL_BATCH_SIZE = 1000
INDEX_NAME = "idx_events_repo_pr_seq"
INDEX_SQLITE = (
    "CREATE INDEX IF NOT EXISTS idx_events_repo_pr_seq "
    "ON events(repo_key, pr_number, seq)")
INDEX_MYSQL = (
    "CREATE INDEX idx_events_repo_pr_seq "
    "ON events(repo_key(191), pr_number, seq)")
_BACKFILL_FILTER = (
    "COALESCE(pr_number,'')='' AND ("
    "payload LIKE '%pr_number%' OR payload LIKE '%pull_request%' "
    "OR payload LIKE '%merge_request%' OR payload LIKE '%object_attributes%')"
)


def _normalize_pr_number(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip().lstrip("#")
    if not text or len(text) > _PR_NUMBER_MAX_LEN:
        return ""
    if not (text.isascii() and text.isdigit()):
        return ""
    return text


def event_pr_number_from_payload(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    candidates = [payload.get("pr_number")]
    for _key in ("pull_request", "merge_request"):
        pr_obj = payload.get(_key)
        if isinstance(pr_obj, dict):
            candidates.extend(pr_obj.get(_f) for _f in ("number", "iid"))
    obj_attrs = payload.get("object_attributes")
    if isinstance(obj_attrs, dict):
        candidates.extend(obj_attrs.get(_f) for _f in ("iid", "number"))
    for candidate in candidates:
        value = _normalize_pr_number(candidate)
        if value:
            return value
    return ""


def _db_setup():
    from src.api import db_setup
    return db_setup


def _is_mysql() -> bool:
    from src.api.db_setup import _mysql_backend
    return bool(_mysql_backend())


def _index_present(c, table: str = TABLE, index_name: str = INDEX_NAME) -> bool:
    try:
        if _is_mysql():
            row = c.execute(
                "SELECT 1 FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? LIMIT 1",
                (table, index_name)).fetchone()
            return bool(row)
        return any(r[1] == index_name
                   for r in c.execute(f"PRAGMA index_list('{table}')").fetchall())
    except Exception:
        return False


def _assert_owner_base_table(c) -> None:
    ds = _db_setup()
    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），pr_number 影子列由 runtime 库补齐")


def _backfill_pr_numbers(conn, c, batch: int = _BACKFILL_BATCH_SIZE) -> int:
    updated = 0
    last_seq = 0
    while True:
        rows = c.execute(
            f"SELECT seq, payload FROM {TABLE} WHERE seq>? AND {_BACKFILL_FILTER} "
            "ORDER BY seq ASC LIMIT ?",
            (last_seq, batch)).fetchall() or []
        if not rows:
            break
        for row in rows:
            last_seq = int(row[0] or 0)
            try:
                payload = json.loads(row[1] or "{}")
            except Exception:
                payload = {}
            pr = event_pr_number_from_payload(payload)
            if not pr:
                continue
            c.execute(
                f"UPDATE {TABLE} SET {COLUMN}=? WHERE seq=? "
                f"AND COALESCE({COLUMN},'')=''", (pr, last_seq))
            updated += int(c.rowcount or 0)
        conn.commit()
    return updated


def ensure_events_pr_number_column(conn=None) -> dict:
    from src.domains.runtime.schema_probe import bump_schema_epoch, invalidate_schema_cache

    ds = _db_setup()
    if conn is None:
        from src.kernel.session_manager import db
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    _assert_owner_base_table(c)
    cs = ds._uc_has_column(c, TABLE, COLUMN) if hasattr(ds, "_uc_has_column") else False
    if not cs:
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True,
                          raise_on_guard=True)
        conn.commit()
        bump_schema_epoch(conn, f"{VERSION} add {TABLE}.{COLUMN}")
        invalidate_schema_cache(f"{VERSION} add {TABLE}.{COLUMN}")
    if not _index_present(c):
        try:
            c.execute(INDEX_MYSQL if _is_mysql() else INDEX_SQLITE)
            conn.commit()
        except Exception as e:
            msg = str(e)
            if not ("1061" in msg or "already exists" in msg.lower()):
                conn.rollback()
                raise
    bump_schema_epoch(conn, f"{VERSION} index {INDEX_NAME}")
    invalidate_schema_cache(f"{VERSION} index {INDEX_NAME}")
    c = conn.cursor()
    updated = _backfill_pr_numbers(conn, c)
    log.info(
        f"{VERSION} events.pr_number 影子列/索引就位，回填 {updated} 行")
    return {"updated": updated, "index": INDEX_NAME}


def verify_events_pr_number_column(conn=None) -> None:
    from src.domains.runtime.schema_probe import invalidate_schema_cache

    ds = _db_setup()
    if conn is None:
        from src.kernel.session_manager import db
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    _assert_owner_base_table(c)
    cols = {r[1] for r in (c.execute(f"PRAGMA table_info({TABLE})").fetchall() or [])}
    if COLUMN not in cols:
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{TABLE}.{COLUMN} 缺失（不盖章，下次启动重试）")
    if not _index_present(c):
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：索引 {INDEX_NAME} 缺失（不盖章，下次启动重试）")
    invalidate_schema_cache(f"{VERSION} post_check")
    log.info(f"{VERSION} post_check 通过：{TABLE}.{COLUMN} + {INDEX_NAME} 在位")


def rollback_events_pr_number(conn=None) -> dict:
    from src.domains.runtime.schema_probe import bump_schema_epoch, invalidate_schema_cache

    ds = _db_setup()
    if conn is None:
        from src.kernel.session_manager import db
        conn = ds._migration_conn("runtime", default=db)
    c = conn.cursor()
    _assert_owner_base_table(c)
    dropped_index = False
    if _index_present(c):
        c.execute(f"DROP INDEX {INDEX_NAME}" if not _is_mysql()
                  else f"ALTER TABLE {TABLE} DROP INDEX {INDEX_NAME}")
        conn.commit()
        bump_schema_epoch(conn, f"{VERSION} rollback index")
        dropped_index = True
    cols = {r[1] for r in (c.execute(f"PRAGMA table_info({TABLE})").fetchall() or [])}
    dropped_column = False
    if COLUMN in cols:
        c.execute(f"ALTER TABLE {TABLE} DROP COLUMN {COLUMN}")
        conn.commit()
        bump_schema_epoch(conn, f"{VERSION} rollback column")
        dropped_column = True
    invalidate_schema_cache(f"{VERSION} rollback")
    return {"dropped_index": dropped_index, "dropped_column": dropped_column}


MIGRATION = {
    "version": VERSION,
    "name": NAME,
    "kind": "backfill",
    "fn": ensure_events_pr_number_column,
    "domains": ("runtime",),
    "post_check": verify_events_pr_number_column,
}
