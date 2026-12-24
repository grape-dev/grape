from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from src.kernel.config import log

TABLE = "grape_t_event_agent_logs"
BACKUP_TABLE = "grape_t_event_agent_logs_backup"
SOURCE_TABLE = "events"

MAX_ROWS = 500
MAX_BYTES = 262_144
MAX_ENTRY_BYTES = 8 * 1024

BACKUP_KEEP_EVENTS = int(os.environ.get("GRAPE_EVENT_AGENT_LOGS_BACKUP_KEEP_EVENTS", "2000"))

MIGRATION_VERSION = "202611250016"
MIGRATION_NAME = "issue4366-event-agent-logs-append-only"

_MIGRATION_CUTOFF: int | None = None


def _db_setup():
    from src.api import db_setup

    return db_setup


def _migration_conn(conn: Any):
    ds = _db_setup()
    return ds._migration_conn("runtime") if conn is None else conn


def _batch_size() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_EVENT_AGENT_LOGS_BATCH", "100")))
    except (TypeError, ValueError):
        return 100


def _serialize_entry(entry: Any) -> tuple[str, int]:
    if not isinstance(entry, dict):
        entry = {"type": "log", "data": entry}
    try:
        raw = json.dumps(entry.get("data"), ensure_ascii=False, default=str)
    except Exception:
        raw = str(entry.get("data"))
    truncated = 0
    if len(raw.encode("utf-8")) > MAX_ENTRY_BYTES:
        cut = raw.encode("utf-8")[:MAX_ENTRY_BYTES]
        while True:
            try:
                raw = cut.decode("utf-8")
                break
            except UnicodeDecodeError:
                cut = cut[:-1]
        truncated = 1
    return raw, truncated


def _split_logs(prev_index: int, agent_logs_raw: str) -> list[tuple]:
    try:
        logs = json.loads(agent_logs_raw) if agent_logs_raw else []
    except Exception:
        return []
    if not isinstance(logs, list):
        return []
    rows = []
    idx = prev_index
    for entry in logs:
        if not isinstance(entry, dict):
            entry = {"type": "log", "data": entry}
        raw, truncated = _serialize_entry(entry)
        idx += 1
        ts = entry.get("ts") or ""
        rows.append((idx, str(entry.get("type") or "log")[:64], str(ts)[:64], raw, truncated))
    rows = rows[-MAX_ROWS:]
    kept: list[tuple] = []
    total = 0
    for row in reversed(rows):
        size = len(row[3].encode("utf-8"))
        if kept and total + size > MAX_BYTES:
            break
        kept.append(row)
        total += size
    kept.reverse()
    return kept


def ensure_tables(conn: Any = None) -> None:
    ds = _db_setup()
    conn = _migration_conn(conn)
    from src.domains.runtime.schema_ddl import (
        _EVENT_AGENT_LOGS_BACKUP_DDL,
        _EVENT_AGENT_LOGS_DDL,
    )

    with (ds.db_lock if conn is ds.db else _null()):
        c = conn.cursor()
        if not ds._table_present(c, TABLE):
            c.execute(_EVENT_AGENT_LOGS_DDL)
        if not ds._table_present(c, BACKUP_TABLE):
            c.execute(_EVENT_AGENT_LOGS_BACKUP_DDL)
        conn.commit()


def _null():
    from contextlib import nullcontext

    return nullcontext()


def _trim_window(c, event_seq: int) -> None:
    row = c.execute(
        f"SELECT MAX(idx) FROM {TABLE} WHERE event_seq=?", (event_seq,)).fetchone()
    max_idx = int((row[0] if row else 0) or 0)
    if max_idx > MAX_ROWS:
        c.execute(
            f"DELETE FROM {TABLE} WHERE event_seq=? AND idx <= ?",
            (event_seq, max_idx - MAX_ROWS))
    rows = c.execute(
        f"SELECT idx, LENGTH(data) FROM {TABLE} WHERE event_seq=? ORDER BY idx ASC",
        (event_seq,)).fetchall()
    total = sum(int(r[1] or 0) for r in rows)
    for r in rows:
        if total <= MAX_BYTES:
            break
        c.execute(f"DELETE FROM {TABLE} WHERE event_seq=? AND idx=?", (event_seq, int(r[0])))
        total -= int(r[1] or 0)


def _trim_backup(c, watermark: "int | None" = None) -> int:
    if watermark is None:
        row = c.execute(f"SELECT MAX(event_seq) FROM {BACKUP_TABLE}").fetchone()
        hi = int((row[0] if row else 0) or 0)
    else:
        hi = int(watermark)
    keep = max(1, int(BACKUP_KEEP_EVENTS))
    if hi <= keep:
        return 0
    cur = c.execute(f"DELETE FROM {BACKUP_TABLE} WHERE event_seq <= ?", (hi - keep,))
    return int(getattr(cur, "rowcount", 0) or 0)


def trim_backup_window(conn: Any = None) -> int:
    ds = _db_setup()
    target = ds.db if conn is None else conn
    with ds.db_lock:
        c = target.cursor()
        try:
            if not ds._table_present(c, BACKUP_TABLE):
                return 0
            removed = _trim_backup(c)
            target.commit()
        finally:
            c.close()
    if removed:
        log.info(f"event agent logs backup trimmed: removed={removed} "
                 f"keep_events={BACKUP_KEEP_EVENTS}")
    return removed


def _current_cutoff(active) -> int:
    ds = _db_setup()
    c = active.cursor()
    if not ds._table_present(c, SOURCE_TABLE):
        return 0
    row = c.execute(f"SELECT MAX(seq) FROM {SOURCE_TABLE}").fetchone()
    try:
        return int((row[0] if row else 0) or 0)
    except (TypeError, ValueError):
        return 0


def migrate_event_agent_logs(conn: Any = None) -> dict:
    global _MIGRATION_CUTOFF
    ds = _db_setup()
    ensure_tables(conn)
    active = _migration_conn(conn)
    stats = {"events": 0, "rows": 0, "batches": 0, "skipped": False, "cutoff": 0}
    if ds._owned_skip(TABLE, "migration"):
        stats["skipped"] = True
        return stats

    _MIGRATION_CUTOFF = _current_cutoff(active)
    stats["cutoff"] = _MIGRATION_CUTOFF

    batch = _batch_size()
    last_seq = 0
    while True:
        with (ds.db_lock if active is ds.db else _null()):
            c = active.cursor()
            if not ds._table_present(c, SOURCE_TABLE):
                stats["skipped"] = True
                return stats
            rows = c.execute(
                f"SELECT seq, agent_logs FROM {SOURCE_TABLE} "
                "WHERE seq > ? AND agent_logs IS NOT NULL AND agent_logs <> '' "
                "ORDER BY seq ASC LIMIT ?",
                (last_seq, batch)).fetchall()
            if not rows:
                active.commit()
                break
            processed = 0
            for seq, raw in rows:
                seq = int(seq)
                last_seq = seq
                processed += 1
                entries = _split_logs(0, raw)
                c.execute(
                    f"INSERT OR IGNORE INTO {BACKUP_TABLE} (event_seq, agent_logs, created_at) "
                    "VALUES (?,?,?)",
                    (seq, raw, datetime.now(timezone.utc).isoformat()))
                for idx, etype, ts, data, truncated in entries:
                    c.execute(
                        f"INSERT OR IGNORE INTO {TABLE} "
                        "(event_seq, idx, type, ts, data, truncated) VALUES (?,?,?,?,?,?)",
                        (seq, idx, etype, ts, data, truncated))
                if entries:
                    _trim_window(c, seq)
                _trim_backup(c, seq)
                c.execute(f"UPDATE {SOURCE_TABLE} SET agent_logs=NULL WHERE seq=?", (seq,))
                stats["events"] += 1
                stats["rows"] += len(entries)
            active.commit()
        stats["batches"] += 1
        if processed < batch:
            break
    log.info(
        f"[Issue #4366] event agent_logs migration: events={stats['events']} "
        f"rows={stats['rows']} batches={stats['batches']} cutoff={stats['cutoff']}")
    return stats


def rollback_cleanup(conn: Any = None) -> dict:
    ds = _db_setup()
    active = _migration_conn(conn)
    stats = {"restored": 0, "deleted_rows": 0, "batches": 0}
    batch = _batch_size()
    last_seq = 0
    while True:
        with (ds.db_lock if active is ds.db else _null()):
            c = active.cursor()
            if not ds._table_present(c, BACKUP_TABLE):
                return stats
            rows = c.execute(
                f"SELECT event_seq, agent_logs FROM {BACKUP_TABLE} "
                "WHERE event_seq > ? ORDER BY event_seq ASC LIMIT ?",
                (last_seq, batch)).fetchall()
            if not rows:
                active.commit()
                break
            for seq, raw in rows:
                seq = int(seq)
                last_seq = seq
                c.execute(f"UPDATE {SOURCE_TABLE} SET agent_logs=? WHERE seq=?", (raw, seq))
                c.execute(f"DELETE FROM {TABLE} WHERE event_seq=?", (seq,))
                stats["restored"] += 1
            active.commit()
        stats["batches"] += 1
        if len(rows) < batch:
            break
    log.warning(
        f"[Issue #4366] rollback_cleanup: restored={stats['restored']} events "
        f"batches={stats['batches']}")
    return stats


def verify_event_agent_logs(conn: Any = None) -> None:
    ds = _db_setup()
    if ds._owned_skip(TABLE, "post_check"):
        return
    active = _migration_conn(conn)
    c = active.cursor()
    if not ds._table_present(c, TABLE):
        raise RuntimeError(
            f"[Issue #4366] {TABLE} 缺失（建表迁移未生效，不盖章，下次启动重试）")
    if not ds._table_present(c, SOURCE_TABLE):
        return
    cutoff = _MIGRATION_CUTOFF
    if cutoff is None:
        if ds._table_present(c, BACKUP_TABLE):
            row = c.execute(f"SELECT MAX(event_seq) FROM {BACKUP_TABLE}").fetchone()
            if row and row[0] is not None:
                cutoff = max(0, int(row[0]))
    if cutoff is None:
        raise RuntimeError(
            "[Issue #4366] 无法确定迁移水位 cutoff（迁移未在本进程留档且备份表为空）"
            "（不盖章，下次启动重跑）")
    row = c.execute(
        f"SELECT COUNT(*) FROM {SOURCE_TABLE} WHERE agent_logs IS NOT NULL AND seq <= ?",
        (cutoff,)).fetchone()
    left = int((row[0] if row else 0) or 0)
    if left:
        raise RuntimeError(
            f"[Issue #4366] {SOURCE_TABLE}.agent_logs 在迁移水位 seq<={cutoff} 内仍有 "
            f"{left} 行非 NULL（存量清理未完成，不盖章，下次启动重试）")
    log.info(
        f"[Issue #4366] post_check 通过：{TABLE} 在位，旧列在水位 seq<={cutoff} 内已全部置 NULL")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": migrate_event_agent_logs,
    "domains": ("runtime",),
    "post_check": verify_event_agent_logs,
}
