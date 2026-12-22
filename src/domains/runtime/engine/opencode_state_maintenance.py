"""opencode 共享状态库体积治理（Issue #6708）。

``worker`` 宿主的 ``~/.local/share/opencode/opencode.db``（会话/消息/part 全量留存）
无保留上限，需要按保留窗口控制体积：删除过期会话及其子表数据，先
``wal_checkpoint(TRUNCATE)`` 再按水位 ``VACUUM``；体积超阈值时先备份再追加一轮
「只留最近会话」的强制回收。失败返回结构化 ``reason``/``error`` 并由调用方显式
上报，不静默。与 ACP 不同：opencode 删库后不会自动重建 schema，因此**不做
archive-and-recreate**，只在原库上增量回收 + VACUUM。

指标：worker 进程不暴露 ``/metrics``（最小依赖无 prometheus_client），沿用
``note_cross_engine`` 的 ``metric=...`` 结构化日志口径（Loki 可采集），并把最近一轮
快照并入 ``worker_metrics_snapshot`` 随心跳上报。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from src.kernel.config import log
from src.domains.runtime.engine.state_db_maintenance import (
    _DbLock,
    _backup_db,
    _batches,
    _checkpoint,
    _connect,
    _env_float,
    _env_int,
    _integrity_check,
    _vacuum,
    db_size_bytes as _size_with_wal,
)

MAX_MB_ENV = "OPENCODE_STATE_DB_MAX_MB"
LOW_WATER_MB_ENV = "OPENCODE_STATE_DB_LOW_WATER_MB"
RETENTION_DAYS_ENV = "OPENCODE_STATE_DB_RETENTION_DAYS"
MIN_SESSIONS_ENV = "OPENCODE_STATE_DB_MIN_SESSIONS"
MIN_INTERVAL_ENV = "OPENCODE_STATE_DB_CLEANUP_MIN_INTERVAL_S"
BACKUP_DIR_ENV = "OPENCODE_STATE_DB_BACKUP_DIR"
FORCE_MIN_IDLE_DAYS_ENV = "OPENCODE_STATE_DB_FORCE_MIN_IDLE_DAYS"

DEFAULT_MAX_MB = 3000.0
DEFAULT_LOW_WATER_MB = 2000.0
DEFAULT_RETENTION_DAYS = 7.0
DEFAULT_MIN_SESSIONS = 20
DEFAULT_MIN_INTERVAL_S = 3600.0
DEFAULT_FORCE_MIN_IDLE_DAYS = 1.0

_RESULT_OK = "ok"
_RESULT_SKIPPED = "skipped"
_RESULT_FAILED = "failed"
_RESULT_FORCED = "forced"
_RESULT_NOT_FOUND = "not_found"

#: 会话子表：删除 ``session`` 前按 ``session_id`` 清空，避免孤儿行撑大库体。
_SESSION_CHILD_TABLES = (
    "part", "session_message", "message", "session_input",
    "session_context_epoch", "todo", "session_share",
)

_metrics_lock = threading.Lock()
_cleanup_counts: dict[str, int] = {}
_bytes_freed_total = 0
_failure_total = 0
#: 最近一轮扫描快照（worker 端唯一真源，单测/巡检可直接读）。
_snapshot: dict[str, Any] = {
    "opencode_state_db_bytes": 0, "opencode_state_db_wal_bytes": 0,
    "opencode_state_db_total_bytes": 0, "opencode_state_db_growth_bytes": 0,
    "opencode_state_db_cleanup_failed_total": 0,
}


@dataclass
class _GrowthState:
    """跨轮差分基准（进程内）：上一轮总体积与采样时刻。"""
    bytes: float = 0.0
    at: float = 0.0


@dataclass
class _ScanCache:
    """默认库（db_path=None）最近一轮扫描结果与采样时刻（TTL 内直接复用）。"""
    taken_at: float = 0.0
    data: dict = field(default_factory=dict)


_growth_state = _GrowthState()
_SCAN_CACHE = _ScanCache()
#: 值待定案：<undecided: 需要单进程状态库扫描耗时与调用频率测量>
#: （登记于 docs/issue-5204/pending-values.md）。
_SCAN_TTL = 60.0


def max_bytes_default() -> int:
    return int(_env_float(MAX_MB_ENV, DEFAULT_MAX_MB) * 1024 * 1024)


def low_water_bytes_default() -> int:
    return int(_env_float(LOW_WATER_MB_ENV, DEFAULT_LOW_WATER_MB) * 1024 * 1024)


def retention_days_default() -> float:
    return _env_float(RETENTION_DAYS_ENV, DEFAULT_RETENTION_DAYS)


def min_sessions_default() -> int:
    return max(0, _env_int(MIN_SESSIONS_ENV, DEFAULT_MIN_SESSIONS))


def min_interval_default() -> float:
    return _env_float(MIN_INTERVAL_ENV, DEFAULT_MIN_INTERVAL_S)


def force_min_idle_days_default() -> float:
    return _env_float(FORCE_MIN_IDLE_DAYS_ENV, DEFAULT_FORCE_MIN_IDLE_DAYS)


def backup_dir_default() -> str:
    configured = (os.environ.get(BACKUP_DIR_ENV) or "").strip()
    if configured:
        return os.path.expanduser(configured)
    return os.path.join(os.path.expanduser("~"), ".cache", "opencode-db-backups")


def opencode_db_path() -> str:
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share")
    return os.path.join(data_home, "opencode", "opencode.db")


def db_size_bytes(db_path: str) -> int:
    return _size_with_wal(db_path)


def _wal_bytes(db_path: str) -> int:
    try:
        return int(os.path.getsize(db_path + "-wal"))
    except OSError:
        return 0


def _stamp_path(db_path: str) -> str:
    return db_path + ".opencode_cleanup.stamp"


def cleanup_due(db_path: str, min_interval_s: Optional[float] = None,
                now: Optional[float] = None) -> bool:
    interval = min_interval_default() if min_interval_s is None else float(min_interval_s)
    if interval <= 0:
        return True
    try:
        with open(_stamp_path(db_path), "r", encoding="utf-8") as f:
            last = float((f.read() or "0").strip())
    except (OSError, ValueError):
        return True
    return (time.time() if now is None else float(now)) - last >= interval


def _write_stamp(db_path: str, now: Optional[float] = None) -> None:
    try:
        with open(_stamp_path(db_path), "w", encoding="utf-8") as f:
            f.write(str(float(time.time() if now is None else now)))
    except OSError:
        pass


def _clear_stamp(db_path: str) -> None:
    try:
        os.remove(_stamp_path(db_path))
    except OSError:
        pass


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    try:
        return [str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
    except Exception:
        return []


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())
    except Exception:
        return False


def _session_activity(conn: sqlite3.Connection) -> Optional[list[tuple[str, float, float]]]:
    """返回 ``(session_id, 最后活跃秒, time_archived)``；无 session 表返回 None。"""
    if not _has_table(conn, "session"):
        return None
    cols = set(_table_columns(conn, "session"))
    if "id" not in cols:
        return None
    sel = ["id"]
    sel.append("COALESCE(time_updated, time_created, 0)" if "time_updated" in cols
               else ("COALESCE(time_created, 0)" if "time_created" in cols else "0"))
    sel.append("COALESCE(time_archived, 0)" if "time_archived" in cols else "0")
    rows = conn.execute(f"SELECT {', '.join(sel)} FROM session").fetchall()
    out: list[tuple[str, float, float]] = []
    for sid, last, archived in rows:
        sid = str(sid or "")
        if not sid:
            continue
        try:
            last_ts = float(last or 0)
        except (TypeError, ValueError):
            last_ts = 0.0
        try:
            archived_ts = float(archived or 0)
        except (TypeError, ValueError):
            archived_ts = 0.0
        out.append((sid, last_ts, archived_ts))
    return out


def _eligible_sessions(activity: list[tuple[str, float, float]], min_sessions: int,
                       cutoff_ts: Optional[float],
                       protect_session_ids: Optional[set[str]] = None
                       ) -> list[tuple[str, float, float]]:
    ordered = sorted(activity, key=lambda item: item[1], reverse=True)
    protected = {sid for sid, _, _ in ordered[:max(0, int(min_sessions))]}
    protected.update(protect_session_ids or set())
    eligible = [item for item in ordered if item[0] not in protected]
    if cutoff_ts is not None:
        eligible = [item for item in eligible if item[1] < cutoff_ts]
    eligible.sort(key=lambda item: item[1])
    return eligible


def _forced_eligible(item: tuple[str, float, float], idle_cutoff_ts: float) -> bool:
    _sid, last_ts, archived_ts = item
    return bool((archived_ts and archived_ts > 0 and last_ts < idle_cutoff_ts)
                or (not archived_ts and last_ts < idle_cutoff_ts))


def _delete_sessions(conn: sqlite3.Connection, session_ids: list[str]) -> int:
    deleted_messages = 0
    for batch in _batches(session_ids, 200):
        marks = ",".join("?" for _ in batch)
        params = tuple(batch)
        for table in _SESSION_CHILD_TABLES:
            if not _has_table(conn, table):
                continue
            if "session_id" not in _table_columns(conn, table):
                continue
            cur = conn.execute(f"DELETE FROM {table} WHERE session_id IN ({marks})", params)
            if table in ("message", "session_message"):
                deleted_messages += int(getattr(cur, "rowcount", 0) or 0)
        conn.execute(f"DELETE FROM session WHERE id IN ({marks})", params)
    return deleted_messages


@dataclass
class MaintenanceResult:
    db_path: str = ""
    before_bytes: int = 0
    after_bytes: int = 0
    freed_bytes: int = 0
    pruned_sessions: int = 0
    pruned_messages: int = 0
    forced_pruned_sessions: int = 0
    result: str = _RESULT_SKIPPED
    reason: str = ""
    backup_path: str = ""
    integrity_before: str = ""
    integrity_after: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path, "before_bytes": self.before_bytes,
            "after_bytes": self.after_bytes, "freed_bytes": self.freed_bytes,
            "pruned_sessions": self.pruned_sessions,
            "pruned_messages": self.pruned_messages,
            "forced_pruned_sessions": self.forced_pruned_sessions,
            "result": self.result, "reason": self.reason,
            "backup_path": self.backup_path,
            "integrity_before": self.integrity_before,
            "integrity_after": self.integrity_after, "error": self.error,
        }


def _record_cleanup(result: str, freed: int = 0) -> None:
    global _bytes_freed_total, _failure_total
    with _metrics_lock:
        _cleanup_counts[result] = _cleanup_counts.get(result, 0) + 1
        _bytes_freed_total += max(0, int(freed))
        if result == _RESULT_FAILED:
            _failure_total += 1


def reset_metrics() -> None:
    global _bytes_freed_total, _failure_total
    with _metrics_lock:
        _cleanup_counts.clear()
        _bytes_freed_total = 0
        _failure_total = 0
        _snapshot["opencode_state_db_cleanup_failed_total"] = 0


def _apply_prune_plan(conn: sqlite3.Connection, db_path: str,
                      plan: list[tuple[str, list[tuple[str, float, float]]]],
                      target_bytes: int, force_idle_days: float,
                      result: MaintenanceResult) -> None:
    """逐轮删除（每轮独立事务 + VACUUM）；体积降到低水位即停止后续轮次。"""
    for round_name, batch in plan:
        ids = [sid for sid, _, _ in batch]
        conn.execute("BEGIN IMMEDIATE")
        try:
            deleted = _delete_sessions(conn, ids)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        result.pruned_sessions += len(ids)
        result.pruned_messages += deleted
        if round_name == "forced":
            result.forced_pruned_sessions += len(ids)
            _record_cleanup(_RESULT_FORCED)
            log.info("opencode state.db forced prune: db=%s pruned=%s idle_days=%s",
                     db_path, len(ids), force_idle_days)
        _vacuum(conn)
        if db_size_bytes(db_path) <= target_bytes:
            break


@dataclass
class PruneOptions:
    """opencode 状态库回收配置（替代长参数列表，集中默认值与语义）。"""
    retention_days: Optional[float] = None
    min_sessions: Optional[int] = None
    backup_dir: Optional[str] = None
    target_bytes: Optional[int] = None
    now: Optional[float] = None
    lock_timeout: float = 0.0
    protect_session_ids: Optional[list[str]] = None
    force_min_idle_days: Optional[float] = None


_PRUNE_OPTION_FIELDS = frozenset(PruneOptions.__dataclass_fields__)


def _coerce_prune_options(options: Optional[PruneOptions],
                          legacy: dict[str, Any]) -> PruneOptions:
    if options is None:
        opts = PruneOptions()
    elif isinstance(options, PruneOptions):
        opts = replace(options)
    else:
        raise TypeError("options must be PruneOptions or None")
    unknown = sorted(set(legacy) - _PRUNE_OPTION_FIELDS)
    if unknown:
        raise TypeError(f"unexpected prune options: {', '.join(unknown)}")
    for key, value in legacy.items():
        if value is not None:
            setattr(opts, key, value)
    return opts


def _plan_prune_rounds(activity: list[tuple[str, float, float]], current: float,
                       retention: float, keep_sessions: int,
                       protect_ids: set[str], force_idle_days: float
                       ) -> list[tuple[str, list[tuple[str, float, float]]]]:
    cutoff = current - retention * 86400.0
    older = _eligible_sessions(activity, keep_sessions, cutoff, protect_ids)
    remaining = _eligible_sessions(activity, keep_sessions, None, protect_ids)
    plan: list[tuple[str, list[tuple[str, float, float]]]] = []
    if older:
        plan.append(("retention", older))
    older_ids = {sid for sid, _, _ in older}
    force_cutoff = current - max(0.0, force_idle_days) * 86400.0
    extra = [item for item in remaining
             if item[0] not in older_ids and _forced_eligible(item, force_cutoff)]
    if extra:
        plan.append(("forced", extra))
    return plan


def _check_prune_preconditions(conn: sqlite3.Connection,
                               result: MaintenanceResult
                               ) -> Optional[list[tuple[str, float, float]]]:
    result.integrity_before = _integrity_check(conn)
    if result.integrity_before != "ok":
        result.result = _RESULT_FAILED
        result.reason = "integrity_before_failed"
        result.error = result.integrity_before
        _record_cleanup(_RESULT_FAILED)
        return None
    activity = _session_activity(conn)
    if activity is None:
        result.result = _RESULT_FAILED
        result.reason = "schema_unrecognized"
        _record_cleanup(_RESULT_FAILED)
        return None
    return activity


def _backup_before_prune(db_path: str, backup_dir: str,
                         result: MaintenanceResult) -> bool:
    try:
        result.backup_path = _backup_db(db_path, backup_dir)
        return True
    except Exception as exc:  # noqa: BLE001 - 备份失败是显式失败结果，不吞异常
        result.result = _RESULT_FAILED
        result.reason = "backup_failed"
        result.error = str(exc)[:300]
        _record_cleanup(_RESULT_FAILED)
        return False


def _apply_and_finalize(conn: sqlite3.Connection, db_path: str,
                        plan: list[tuple[str, list[tuple[str, float, float]]]],
                        target_bytes: int, force_idle_days: float,
                        result: MaintenanceResult) -> None:
    try:
        _apply_prune_plan(conn, db_path, plan, target_bytes, force_idle_days, result)
        result.integrity_after = _integrity_check(conn)
        _checkpoint(conn)
        result.after_bytes = db_size_bytes(db_path)
        result.freed_bytes = max(0, result.before_bytes - result.after_bytes)
        if result.integrity_after != "ok":
            raise RuntimeError(f"integrity_after_failed: {result.integrity_after}")
        result.result = _RESULT_OK
        _record_cleanup(_RESULT_OK, result.freed_bytes)
    except Exception as exc:  # noqa: BLE001 - 巡检失败需落结构化原因，不静默
        result.result = _RESULT_FAILED
        result.error = str(exc)[:300]
        _record_cleanup(_RESULT_FAILED)


def prune_and_vacuum(db_path: str, options: Optional[PruneOptions] = None,
                     **legacy: Any) -> MaintenanceResult:
    """按保留窗口/最小会话数/水位回收 opencode 状态库（配置见 ``PruneOptions``）。"""
    opts = _coerce_prune_options(options, legacy)
    result = MaintenanceResult(db_path=db_path)
    if not os.path.isfile(db_path):
        result.reason = _RESULT_NOT_FOUND
        _record_cleanup(_RESULT_SKIPPED)
        return result

    retention = (retention_days_default() if opts.retention_days is None
                 else float(opts.retention_days))
    keep_sessions = (min_sessions_default() if opts.min_sessions is None
                     else max(0, int(opts.min_sessions)))
    target = (low_water_bytes_default() if opts.target_bytes is None
              else max(0, int(opts.target_bytes)))
    force_idle_days = (force_min_idle_days_default()
                       if opts.force_min_idle_days is None
                       else float(opts.force_min_idle_days))
    protect_ids = {str(s).strip() for s in (opts.protect_session_ids or [])
                   if str(s).strip()}
    current = time.time() if opts.now is None else float(opts.now)
    result.before_bytes = db_size_bytes(db_path)

    with _DbLock(db_path, timeout=opts.lock_timeout) as locked:
        if not locked:
            result.reason = "locked"
            _record_cleanup(_RESULT_SKIPPED)
            return result
        try:
            conn = _connect(db_path)
        except Exception as exc:  # noqa: BLE001 - 连接失败落结构化结果
            result.result = _RESULT_FAILED
            result.error = f"open_failed: {exc}"
            _record_cleanup(_RESULT_FAILED)
            return result
        try:
            activity = _check_prune_preconditions(conn, result)
            if activity is None:
                return result
            plan = _plan_prune_rounds(activity, current, retention, keep_sessions,
                                      protect_ids, force_idle_days)
            if not _backup_before_prune(db_path, opts.backup_dir or backup_dir_default(),
                                        result):
                return result
            _apply_and_finalize(conn, db_path, plan, target, force_idle_days, result)
            return result
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 关闭失败不覆盖主结果
                pass

def scan_state_db_size(db_path: Optional[str] = None, now: Optional[float] = None) -> dict[str, Any]:
    current = time.time() if now is None else float(now)
    target = db_path or opencode_db_path()
    if db_path is None:
        if _SCAN_CACHE.data and current - _SCAN_CACHE.taken_at < _SCAN_TTL:
            return dict(_SCAN_CACHE.data)
    total = db_size_bytes(target)
    wal = _wal_bytes(target)
    growth = max(0, total - int(_growth_state.bytes)) if _growth_state.at and total >= _growth_state.bytes else 0
    window = int(current - _growth_state.at) if _growth_state.at else 0
    _growth_state.bytes = float(total)
    _growth_state.at = current
    data = {
        "bytes": total, "wal_bytes": wal, "db_bytes": max(0, total - wal),
        "growth_bytes": growth, "growth_window_s": window,
    }
    if db_path is None:
        _SCAN_CACHE.data = data
        _SCAN_CACHE.taken_at = current
    return dict(data)


def metrics_snapshot(db_path: Optional[str] = None) -> dict[str, Any]:
    """最近一轮体积/成本/失败快照（随心跳上报；同时回写模块级快照）。"""
    scanned = scan_state_db_size(db_path)
    with _metrics_lock:
        counts = dict(_cleanup_counts)
        freed = int(_bytes_freed_total)
        failures = int(_failure_total)
    _snapshot.update({
        # 命名口径：*_bytes = 主库文件；*_total_bytes = 主库 + WAL 合计。
        "opencode_state_db_bytes": float(scanned.get("db_bytes", 0)),
        "opencode_state_db_wal_bytes": float(scanned.get("wal_bytes", 0)),
        "opencode_state_db_total_bytes": float(scanned.get("bytes", 0)),
        "opencode_state_db_growth_bytes": float(scanned.get("growth_bytes", 0)),
        "opencode_state_db_cleanup_counts": json.dumps(counts, ensure_ascii=False, sort_keys=True),
        "opencode_state_db_bytes_freed_total": float(freed),
        "opencode_state_db_cleanup_failed_total": failures,
    })
    return dict(_snapshot)


def check_state_db_size(db_path: Optional[str] = None,
                        threshold_mb: Optional[float] = None,
                        low_water_mb: Optional[float] = None,
                        retention_days: Optional[float] = None,
                        min_sessions: Optional[int] = None,
                        min_interval_s: Optional[float] = None,
                        backup_dir: Optional[str] = None,
                        now: Optional[float] = None,
                        protect_session_ids: Optional[list[str]] = None,
                        force: bool = False) -> MaintenanceResult:
    """体积超阈值时按保留窗口回收；节流窗口内不重复执行。

    返回最近一次 ``MaintenanceResult``（``result`` 为 skipped/not_found 时调用方据此
    区分「未超阈值」与「失败」，失败必须显式上报，不静默）。
    """
    max_mb = _env_float(MAX_MB_ENV, DEFAULT_MAX_MB) if threshold_mb is None else float(threshold_mb)
    low_mb = (_env_float(LOW_WATER_MB_ENV, DEFAULT_LOW_WATER_MB)
              if low_water_mb is None else float(low_water_mb))
    max_size = int(max_mb * 1024 * 1024)
    low_size = int(low_mb * 1024 * 1024)
    target = db_path or opencode_db_path()
    current = time.time() if now is None else float(now)

    out = MaintenanceResult(db_path=target)
    if not os.path.isfile(target):
        out.reason = _RESULT_NOT_FOUND
        return out
    out.before_bytes = db_size_bytes(target)
    out.after_bytes = out.before_bytes
    if out.before_bytes <= max_size:
        return out
    if not force and not cleanup_due(target, min_interval_s, current):
        out.reason = "throttled"
        metrics_snapshot(target)
        return out

    cleanup = prune_and_vacuum(
        target,
        PruneOptions(
            retention_days=retention_days,
            min_sessions=min_sessions,
            backup_dir=backup_dir,
            target_bytes=low_size,
            now=current,
            protect_session_ids=protect_session_ids,
        ),
    )
    if cleanup.result in (_RESULT_FAILED, _RESULT_SKIPPED):
        # 失败/锁跳过时清 stamp，避免失败后 1 小时全部 throttle 扩大膨胀窗口。
        _clear_stamp(target)
    else:
        _write_stamp(target, current)
    out = cleanup
    snap = metrics_snapshot(target)
    if cleanup.result == _RESULT_FAILED:
        log.warning(
            "OPENCODE_STATE_DB_CLEANUP_FAILED: db=%s reason=%s error=%s "
            "metric=grape_opencode_state_db_cleanup_failed_total value=%s",
            target, cleanup.reason or "-", cleanup.error or "-",
            snap.get("opencode_state_db_cleanup_failed_total", 0))
    elif cleanup.result == _RESULT_OK:
        log.info(
            "OPENCODE_STATE_DB_CLEANUP: db=%s before=%s after=%s freed=%s "
            "pruned_sessions=%s pruned_messages=%s forced=%s backup=%s "
            "metric=grape_opencode_state_db_total_bytes value=%s "
            "metric=grape_opencode_state_db_bytes_freed_total value=%s",
            target, cleanup.before_bytes, cleanup.after_bytes, cleanup.freed_bytes,
            cleanup.pruned_sessions, cleanup.pruned_messages,
            cleanup.forced_pruned_sessions, cleanup.backup_path, cleanup.after_bytes,
            snap.get("opencode_state_db_bytes_freed_total", 0))
        if cleanup.after_bytes > max_size:
            # 强制回收后仍超阈值：保留/活跃会话撑住体积，只减不清——显式上报水位，
            # 不把「仍在阈值上」伪装成「已恢复」。
            out.reason = "still_over_threshold"
            log.warning(
                "OPENCODE_STATE_DB_STILL_OVER_THRESHOLD: db=%s after=%s max=%s "
                "freed=%s pruned_sessions=%s "
                "metric=grape_opencode_state_db_total_bytes value=%s",
                target, cleanup.after_bytes, max_size, cleanup.freed_bytes,
                cleanup.pruned_sessions, cleanup.after_bytes)
    return out