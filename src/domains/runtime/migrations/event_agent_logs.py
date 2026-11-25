"""Issue #4366：`events.agent_logs` 拆条进 append-only 子表 + 存量清理（可回滚）。

背景
----
生产 2026-11-25 13:52–13:54 四台主控同时持有进程级 db_lock 78–121s：`report_messages`
在全局锁内对 `events.agent_logs` 做「SELECT 全量 → 拼接 → UPDATE 整列」。单行最大
852,523 字符（≈833KB），>100KB 66 行、>500KB 8 行；整列重写叠加 InnoDB 行锁排队，
把毫秒级 UPDATE 拖成分钟级，claim/heartbeat/tags 全部排队（819 次 499、212 次 502）。

本迁移做三件事（在线、幂等、可回滚，不长时间持有全局锁）：

1. 补建 `grape_t_event_agent_logs`（append-only 明细）与 `grape_t_event_agent_logs_backup`
   （存量快照）。新装库由 `runtime.schema_ddl` 直接建表，本迁移只为存量库补。
2. 存量 `events.agent_logs` 按 JSON 拆条写入子表（单条 >8KB 截断、按 500 条/256KB 窗口裁剪），
   原文先写备份表，再把旧列置 NULL —— 清理后 `MAX(LENGTH(agent_logs))` 对已迁移行为 0。
3. 提供 `rollback_cleanup()`：从备份表恢复旧列并删除对应子表行（运维回滚入口 + 单测）。

为什么必须拆条后置 NULL（而不是保留旧列双写）
--------------------------------------------
旧列只要还在被写，就仍然是「整列重写」的来源；灰度期由读侧 `get_agent_logs`
「新表空 → 回退旧列」兜住 direct 路径（direct executor 只在终态写旧列，不进 report_messages）。

为什么不一次性持全局锁扫全表
----------------------------
`events` 是热表（41,991 行）。迁移按 `seq` keyset 分批（默认 100 事件/批），每批只在
`db_lock` 内做短 insert/update，批间释放；批大小可用 `GRAPE_EVENT_AGENT_LOGS_BATCH` 调。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from src.kernel.config import log

TABLE = "grape_t_event_agent_logs"
BACKUP_TABLE = "grape_t_event_agent_logs_backup"
SOURCE_TABLE = "events"

#: append-only 表的硬上限（与 event_store.append_event_agent_logs 同口径）
MAX_ROWS = 500
MAX_BYTES = 262_144
MAX_ENTRY_BYTES = 8 * 1024

MIGRATION_VERSION = "202611250012"
MIGRATION_NAME = "issue4366-event-agent-logs-append-only"


def _db_setup():
    """延迟取 db_setup（启动期循环导入：db_setup 在文件末尾才 import 本模块）。"""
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
    """单条日志 → (JSON 文本, truncated)。超 MAX_ENTRY_BYTES 截断并标注。"""
    if not isinstance(entry, dict):
        entry = {"type": "log", "data": entry}
    try:
        raw = json.dumps(entry.get("data"), ensure_ascii=False, default=str)
    except Exception:
        raw = str(entry.get("data"))
    truncated = 0
    if len(raw.encode("utf-8")) > MAX_ENTRY_BYTES:
        cut = raw.encode("utf-8")[:MAX_ENTRY_BYTES]
        # 避免截断在多字节字符中间：逐字节回退到可解码位置
        while True:
            try:
                raw = cut.decode("utf-8")
                break
            except UnicodeDecodeError:
                cut = cut[:-1]
        truncated = 1
    return raw, truncated


def _split_logs(prev_index: int, agent_logs_raw: str) -> list[tuple]:
    """旧列 JSON → 子表行（保持顺序、按上限裁剪，仅保留最新窗口）。"""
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
    # 先到为准：仅保留最近 MAX_ROWS 条；字节上限从最新往回累计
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
    """建主表 + 备份表（幂等；新装库由 schema_ddl 已建，这里只补存量库）。"""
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
    """按 500 条 / 256KB 窗口裁剪（从最旧删）。"""
    # 行数窗口
    row = c.execute(
        f"SELECT MAX(idx) FROM {TABLE} WHERE event_seq=?", (event_seq,)).fetchone()
    max_idx = int((row[0] if row else 0) or 0)
    if max_idx > MAX_ROWS:
        c.execute(
            f"DELETE FROM {TABLE} WHERE event_seq=? AND idx <= ?",
            (event_seq, max_idx - MAX_ROWS))
    # 字节窗口：从旧到新累计，超出则删最旧
    rows = c.execute(
        f"SELECT idx, LENGTH(data) FROM {TABLE} WHERE event_seq=? ORDER BY idx ASC",
        (event_seq,)).fetchall()
    total = sum(int(r[1] or 0) for r in rows)
    for r in rows:
        if total <= MAX_BYTES:
            break
        c.execute(f"DELETE FROM {TABLE} WHERE event_seq=? AND idx=?", (event_seq, int(r[0])))
        total -= int(r[1] or 0)


def migrate_event_agent_logs(conn: Any = None) -> dict:
    """建表 + 存量拆条清理；返回统计（日志/用例断言用）。"""
    ds = _db_setup()
    ensure_tables(conn)
    active = _migration_conn(conn)
    stats = {"events": 0, "rows": 0, "batches": 0, "skipped": False}
    if ds._owned_skip(TABLE, "migration"):
        stats["skipped"] = True
        return stats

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
                # 快照原文（幂等：已备份的行不覆盖）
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
                c.execute(f"UPDATE {SOURCE_TABLE} SET agent_logs=NULL WHERE seq=?", (seq,))
                stats["events"] += 1
                stats["rows"] += len(entries)
            active.commit()
        stats["batches"] += 1
        if processed < batch:
            break
    log.info(
        f"[Issue #4366] event agent_logs migration: events={stats['events']} "
        f"rows={stats['rows']} batches={stats['batches']}")
    return stats


def rollback_cleanup(conn: Any = None) -> dict:
    """回滚存量清理：备份表 → events.agent_logs，并删除对应子表行。

    只恢复备份表里存在的事件（迁移过的事件）；其它事件不受影响。
    """
    ds = _db_setup()
    active = _migration_conn(conn)
    stats = {"restored": 0, "deleted_rows": 0}
    with (ds.db_lock if active is ds.db else _null()):
        c = active.cursor()
        if not ds._table_present(c, BACKUP_TABLE):
            return stats
        rows = c.execute(
            f"SELECT event_seq, agent_logs FROM {BACKUP_TABLE}").fetchall()
        for seq, raw in rows:
            seq = int(seq)
            c.execute(f"UPDATE {SOURCE_TABLE} SET agent_logs=? WHERE seq=?", (raw, seq))
            c.execute(f"DELETE FROM {TABLE} WHERE event_seq=?", (seq,))
            stats["restored"] += 1
        active.commit()
    log.warning(f"[Issue #4366] rollback_cleanup: restored={stats['restored']} events")
    return stats


def verify_event_agent_logs(conn: Any = None) -> None:
    """post_check：主表在位且旧列已无残留（NULL），否则不盖章、下次启动重试。"""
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
    row = c.execute(
        f"SELECT COUNT(*) FROM {SOURCE_TABLE} WHERE agent_logs IS NOT NULL").fetchone()
    left = int((row[0] if row else 0) or 0)
    if left:
        raise RuntimeError(
            f"[Issue #4366] {SOURCE_TABLE}.agent_logs 仍有 {left} 行非 NULL"
            "（存量清理未完成，不盖章，下次启动重试）")
    log.info(f"[Issue #4366] post_check 通过：{TABLE} 在位且旧列已全部置 NULL")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": migrate_event_agent_logs,
    "domains": ("runtime",),
    "post_check": verify_event_agent_logs,
}