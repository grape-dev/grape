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
「子表 + 旧列合并」兜住 direct 路径（direct executor 只在终态写旧列，不进 report_messages）。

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

#: 备份表保留窗口（A7 五源）：主表按事件窗口裁剪（500 行 / 256KB），备份表若不裁
#: 会随 events 行数单调增长。这里按「最近 N 个事件」保留原文快照——N=2000 与
#: events 日均写入同量级，够覆盖「事故当天回查原文」；env 可调
#: `GRAPE_EVENT_AGENT_LOGS_BACKUP_KEEP_EVENTS`。单条备份 ≈8KB 上限 → 2000 条 ≈16MB。
#: 实际单日事件量与回查窗口未实测 → <undecided: events 日增量与备份表实际占用实测>。
BACKUP_KEEP_EVENTS = int(os.environ.get("GRAPE_EVENT_AGENT_LOGS_BACKUP_KEEP_EVENTS", "2000"))

MIGRATION_VERSION = "202611250016"
MIGRATION_NAME = "issue4366-event-agent-logs-append-only"

#: 本次迁移开始时的 events.seq 水位（QA Critical-1）。
#: post_check 只校验 seq <= 水位的存量行；水位之后新写入旧列的终态/直连路径
#: 属「迁移后写」，不影响盖章，避免 post_check 永不收敛并反复把新标注清空。
_MIGRATION_CUTOFF: int | None = None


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


def _trim_backup(c, watermark: "int | None" = None) -> int:
    """备份表按 event_seq 窗口裁剪：保留最近 BACKUP_KEEP_EVENTS 个事件的快照。

    ``watermark`` 是本次搬行推进到的事件水位（迁移批内传入当前 seq）；只裁
    ``<= watermark - keep`` 的行，水位之后的备份（尚未搬行）一律不动。
    不传水位时退化为按全表 MAX(event_seq) 计算（供 ``trim_backup_window`` 维护调用）。

    返回删除行数。幂等：无可删行时返回 0。
    """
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
    """维护入口：单独裁一次备份表（供 sweeper/运维脚本调用，与迁移内裁剪同口径）。"""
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
    """迁移起始水位 = ``MAX(events.seq)``；表缺失/空表按 0 处理。"""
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
    """建表 + 存量拆条清理；返回统计（日志/用例断言用）。"""
    global _MIGRATION_CUTOFF
    ds = _db_setup()
    ensure_tables(conn)
    active = _migration_conn(conn)
    stats = {"events": 0, "rows": 0, "batches": 0, "skipped": False, "cutoff": 0}
    if ds._owned_skip(TABLE, "migration"):
        stats["skipped"] = True
        return stats

    # Critical-1：进入清理前抓取 seq 水位并留档，post_check 只按它判定存量收敛。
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
    """回滚存量清理：备份表 → events.agent_logs，并删除对应子表行。

    只恢复备份表里存在的事件（迁移过的事件）；其它事件不受影响。

    Required-2：与 migrate 一样按 ``event_seq`` keyset 分批，批间提交释放
    runtime 域锁——备份表里是 833KB 级存量原文，全表拉取+逐行写在锁内会把
    进程级全局锁（单库拓扑）拖到分钟级，正是本 Issue 要消除的故障形态。
    """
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
    """post_check：主表在位且**迁移水位内的**旧列已无残留（NULL）。

    Critical-1：判据必须以 fn 起始 ``MAX(events.seq)`` 为界。旧列仍在被终态写路径
    （``_write_event_payload_fields``）与 direct 路径写入，若校验全表非 NULL，
    滚动重启时其它实例完成任一任务就会把迁移判为「未收敛」→ 永不盖章 → 每次启动
    重跑 fn 并把新写入的物化/一致性标注再次置 NULL。水位之后的写入属「迁移后写」，
    不影响盖章。水位在无法确定时（既非本进程 fn 留档、备份表也无从推断）拒绝盖章，
    让迁移在下次启动重跑，避免假绿。
    """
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
        # 跨进程/撞号 reconcile：从备份表最高 event_seq 还原水位（-1=无存量）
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