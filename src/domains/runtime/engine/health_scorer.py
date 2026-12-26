import json
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import NamedTuple

from src.kernel.config import log
from src.kernel.lock_instrument import lock_owner
from src.domains.runtime.engine.finish_reason import counts_as_success
from src.domains.runtime.engine.sandbox_resource import (
    PROBE_EVIDENCE_TTL_SECONDS as PROBE_EVIDENCE_TTL_SECONDS_SHARED,
)
from src.domains.runtime.engine.health import (
    PROBE_CONCURRENT_STATUS as _PROBE_CONCURRENT_STATUS,
    is_concurrent_occupied as _is_concurrent_occupied,
)
from src.domains.runtime.engine import obs_counter as _obs_counter_mod


_COUNTED_STATUSES = ("completed", "failed", "cancelled", "timeout_failed")
_EXCLUDED_FAILURE_CATEGORIES = ("sandbox_resource",)

_WINDOW_DAYS = int(os.environ.get("HEALTH_WINDOW_DAYS", "7"))
_CACHE_TTL = int(os.environ.get("HEALTH_CACHE_TTL", "60"))
_HEALTH_THRESHOLD = int(os.environ.get("HEALTH_SCORE_THRESHOLD", "30"))
_MAX_CONSECUTIVE_FAILURES = int(os.environ.get("HEALTH_MAX_CONSECUTIVE_FAILURES", "5"))
_HEARTBEAT_STALE_SECONDS = int(os.environ.get("HEALTH_HEARTBEAT_STALE_SECONDS", "100"))
_HEARTBEAT_INTERVAL_SECONDS = float(os.environ.get("RUNTIME_HEARTBEAT_INTERVAL", "15"))
_HEARTBEAT_MISSES_THRESHOLD = int(os.environ.get("HEALTH_HEARTBEAT_MISSES_THRESHOLD", "3"))
_HEARTBEAT_PROBE_TRANSIENT_FAILS = int(os.environ.get(
    "HEALTH_PROBE_TRANSIENT_FAILS", "2"))


def _heartbeat_stale_threshold() -> int:
    try:
        stale = int(os.environ.get("HEALTH_HEARTBEAT_STALE_SECONDS", str(_HEARTBEAT_STALE_SECONDS)))
    except (TypeError, ValueError):
        stale = _HEARTBEAT_STALE_SECONDS
    try:
        interval = float(os.environ.get("RUNTIME_HEARTBEAT_INTERVAL", str(_HEARTBEAT_INTERVAL_SECONDS)))
    except (TypeError, ValueError):
        interval = _HEARTBEAT_INTERVAL_SECONDS
    try:
        misses = int(os.environ.get("HEALTH_HEARTBEAT_MISSES_THRESHOLD", str(_HEARTBEAT_MISSES_THRESHOLD)))
    except (TypeError, ValueError):
        misses = _HEARTBEAT_MISSES_THRESHOLD
    return int(max(stale, interval * max(1, misses)))
_MIN_SAMPLES = int(os.environ.get("HEALTH_MIN_SAMPLES", "5"))
_FAILURE_DECAY_HOURS = float(os.environ.get("HEALTH_FAILURE_DECAY_HOURS", "72"))


_cache: dict = {}
_cache_lock = threading.Lock()


def _db():
    from src.kernel.owner_db import owner_db
    return owner_db("runtime")


def _score_db():
    from src.kernel.owner_db import owner_db
    return owner_db("insight")


def _lock():
    from src.kernel.owner_db import owner_lock
    return owner_lock("runtime")


# ===== Issue #6808：runtime_health_scores 缺列告警去重（进程内每列只发一次）=====
# 缺列态下 read_score 每请求抛 1054，若无条件 WARNING 会每请求刷一条（mgmt 实测
# 3087 条/1h、覆盖 199 个 runtime）；改为按 (table, column) 去重，读路径一条 ERROR、
# 写路径降级分支一条 WARNING，其余重复失败只 log.debug。
_HEALTH_SCORES_TABLE = "runtime_health_scores"
# read_score SELECT / _persist_score INSERT 引用的表列（只探清单内列，不做全库扫描）。
_HEALTH_SCORES_COLUMNS = (
    "health_score", "total_tasks", "failed_tasks", "completed_tasks",
    "consecutive_failures", "failure_rate", "last_status", "window_days",
    "updated_at", "failed_tasks_effective", "last_failure_at", "zero_delivery_tasks",
)
_COLUMN_ALARM_REMEDIATION = (
    "确认迁移 202612150004 已盖章（grape_t_schema_migrations）"
    "并执行 python3 scripts/domain_view_freshness.py --repair 重建跨域视图")
_column_alarms: set[tuple[str, str]] = set()
_column_alarm_lock = threading.Lock()


def _reset_column_alarm() -> None:
    """清空缺列告警去重态（供单测断言「两次失败 → 只 1 条日志」）。"""
    with _column_alarm_lock:
        _column_alarms.clear()


def _alarm_missing_columns(level: str, context: str) -> list:
    """逐列定位缺失列并按列名只告警一次；返回缺失列清单（空 = 异常另有原因）。"""
    from src.domains.runtime import schema_probe

    try:
        c = _db().cursor()
        missing = [col for col in _HEALTH_SCORES_COLUMNS
                   if not schema_probe.column_exists(c, _HEALTH_SCORES_TABLE, col)]
    except Exception as e:
        log.debug(f"health_scorer: 缺列探测失败（{context}）: {e}")
        return []
    for col in missing:
        key = (_HEALTH_SCORES_TABLE, col)
        with _column_alarm_lock:
            if key in _column_alarms:
                log.debug(f"health_scorer: {_HEALTH_SCORES_TABLE} 缺列 {col}（已告警，仍降级: {context}）")
                continue
            _column_alarms.add(key)
        getattr(log, level)(
            f"health_scorer: {_HEALTH_SCORES_TABLE} 缺列 {col}，{context}"
            f"（remediation: {_COLUMN_ALARM_REMEDIATION}）")
    return missing


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _window_start() -> str:
    return (_utcnow() - timedelta(days=_WINDOW_DAYS)).isoformat()


def _decay_start() -> str:
    return _to_sql_utc((_utcnow() - timedelta(hours=_FAILURE_DECAY_HOURS)).isoformat())


def _effective_window_start(runtime_id: int) -> str:
    window = _window_start()
    reset_at = ""
    try:
        with _lock():
            c = _db().cursor()
            c.execute("SELECT health_reset_at FROM agent_runtimes WHERE id=?",
                      (runtime_id,))
            row = c.fetchone()
            reset_at = (row[0] or "") if row else ""
    except Exception as e:
        log.warning(f"health_scorer: fetch health_reset_at failed for runtime={runtime_id}: {e}")
        return window
    if not reset_at:
        return window
    try:
        ts = datetime.fromisoformat(reset_at)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        win_dt = datetime.fromisoformat(window)
        if win_dt.tzinfo is None:
            win_dt = win_dt.replace(tzinfo=timezone.utc)
        return ts.isoformat() if ts > win_dt else window
    except Exception:
        return window


_SQL_DT_FMT = "%Y-%m-%dT%H:%M:%S"


def _to_sql_utc(ts) -> str:
    if isinstance(ts, datetime):
        dt = ts
    else:
        s = (ts or "").strip()
        if not s:
            return ""
        body = s
        if body.endswith("Z"):
            body = body[:-1]
        elif body.endswith(("+00:00", "-00:00")):
            body = body[:-6]
        if len(body) >= 19 and body[10] == "T":
            tail = body[19:]
            if tail == "" or tail.startswith("."):
                return body[:19]
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime(_SQL_DT_FMT)



def _consecutive_failure_penalty(consecutive_failures: "int | Decimal | None") -> int:
    n = int(consecutive_failures or 0)
    if n <= 0:
        return 0
    return n * 15


def _compute_health_score(total: "int | Decimal | None", failed: "int | Decimal | None",
                          consecutive_failures: "int | Decimal | None") -> int:
    if int(total or 0) <= 0:
        return 100
    total = int(total or 0)
    failed = int(failed or 0)
    consecutive_failures = int(consecutive_failures or 0)
    if total < _MIN_SAMPLES:
        failure_rate = failed / _MIN_SAMPLES
        penalty = 0
    else:
        failure_rate = failed / total if total > 0 else 0.0
        penalty = _consecutive_failure_penalty(consecutive_failures)
    base_score = round(100 * (1 - failure_rate * 0.5))
    score = base_score - penalty
    return max(0, min(100, score))


def _snapshot_read_lock():
    try:
        from src.kernel.session_manager import _is_mysql_backend
        if _is_mysql_backend():
            from contextlib import nullcontext
            return nullcontext()
    except Exception as _e:
        log.debug(f"health_scorer: mysql backend probe failed, fall back to sqlite: {_e}")
    return _lock()


class _TaskStatsRow(NamedTuple):
    status: object
    completed_at: object
    exit_code: object = None
    failure_category: str = ""
    task_id: object = ""
    result_text: object = ""
    errors: object = None


def _normalize_task_row(raw) -> _TaskStatsRow:
    if isinstance(raw, _TaskStatsRow):
        return raw
    it = iter(raw)
    status = next(it, "")
    completed_at = next(it, "")
    exit_code = next(it, None)
    category = next(it, "")
    task_id = next(it, "")
    result_text = next(it, "")
    errors = next(it, None)
    return _TaskStatsRow(
        status=status,
        completed_at=completed_at,
        exit_code=exit_code,
        failure_category=str(category or ""),
        task_id=task_id if task_id is not None else "",
        result_text=result_text if result_text is not None else "",
        errors=errors,
    )


def _task_row_from_mapping(data: dict) -> _TaskStatsRow:
    return _TaskStatsRow(
        status=data.get("status"),
        completed_at=data.get("completed_at"),
        exit_code=data.get("exit_code"),
        failure_category=data.get("failure_category") or "",
        task_id=(data.get("id") if data.get("id") is not None else ""),
        result_text=(data.get("result_text")
                     if data.get("result_text") is not None else ""),
        errors=data.get("errors"),
    )


def _snapshot_index_hint() -> str:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        if _is_mysql_backend():
            return " FORCE INDEX (idx_tasks_status_completed_id)"
    except Exception:
        return ""
    return ""


def _query_snapshot_page(cols: list, runtime_id: int, window: str, status: str,
                         cursor, null_phase: bool) -> list:
    where = "WHERE status=? AND runtime_id=? AND created_at >= ? "
    params: list = [status, runtime_id, window]
    if null_phase:
        where += "AND completed_at IS NULL "
        if cursor is not None:
            where += "AND id < ? "
            params.append(cursor[1])
        order = "ORDER BY id DESC LIMIT ?"
    else:
        where += "AND completed_at IS NOT NULL "
        if cursor is not None:
            where += ("AND (completed_at < ? OR (completed_at = ? AND id < ?)) ")
            params.extend([cursor[0], cursor[0], cursor[1]])
        order = "ORDER BY completed_at DESC, id DESC LIMIT ?"
    params.append(_SNAPSHOT_PAGE_SIZE)
    sql = ("SELECT " + ", ".join(cols) + " FROM agent_tasks" +
           _snapshot_index_hint() + " " + where + order)
    with _snapshot_read_lock():
        c = _db().cursor()
        c.execute(sql, params)
        return [_task_row_from_mapping(dict(zip(cols, row)))
                for row in list(c.fetchall() or [])]


def _collect_status_rows(cols: list, runtime_id: int, window: str,
                         status: str) -> list:
    collected: list = []
    for null_phase in (False, True):
        cursor = None
        while True:
            page = _query_snapshot_page(cols, runtime_id, window, status,
                                        cursor, null_phase)
            collected.extend(page)
            if len(page) < _SNAPSHOT_PAGE_SIZE:
                break
            last = page[-1]
            cursor = (last.completed_at, last.task_id)
    return collected


def _snapshot_order_key(row: _TaskStatsRow) -> tuple:
    return (row.completed_at is not None,
            str(row.completed_at or ""),
            str(row.task_id or ""))


def _snapshot_task_rows(runtime_id: int, window: str) -> tuple[list, str, int]:
    rows: list = []
    last_status = ""
    zero_delivery = 0
    try:
        from src.domains.runtime.engine.result_validity import zero_delivery_categories
        zero_categories = zero_delivery_categories()
        base_cols = ("status", "completed_at", "exit_code")
        optional_cols = ("failure_category", "id", "result_text", "errors")
        from src.domains.runtime.schema_probe import available_columns
        with lock_owner(f"health:stats:{runtime_id}"):
            with _snapshot_read_lock():
                probe_cursor = _db().cursor()
                cols = list(base_cols) + available_columns(
                    probe_cursor, "agent_tasks", optional_cols)
            for status in _COUNTED_STATUSES:
                rows.extend(_collect_status_rows(cols, runtime_id, window, status))
            rows.sort(key=_snapshot_order_key, reverse=True)
            with _snapshot_read_lock():
                c = _db().cursor()
                _seg_ph = ",".join("?" for _ in _COUNTED_STATUSES)
                _base_cols = ("status", "completed_at", "exit_code")
                _optional = ("failure_category", "id", "result_text", "errors")
                from src.domains.runtime.schema_probe import available_columns
                _cols = list(_base_cols) + available_columns(
                    c, "agent_tasks", _optional)
                c.execute(
                    "SELECT " + ", ".join(_cols) +
                    " FROM agent_tasks "
                    "WHERE runtime_id=? AND created_at >= ? "
                    f"AND status IN ({_seg_ph}) "
                    "ORDER BY completed_at DESC",
                    (runtime_id, window, *_COUNTED_STATUSES))
                rows = []
                for _row in list(c.fetchall() or []):
                    _data = dict(zip(_cols, _row))
                    rows.append(_TaskStatsRow(
                        status=_data.get("status"),
                        completed_at=_data.get("completed_at"),
                        exit_code=_data.get("exit_code"),
                        failure_category=_data.get("failure_category") or "",
                        task_id=(_data.get("id")
                                 if _data.get("id") is not None else ""),
                        result_text=(_data.get("result_text")
                                     if _data.get("result_text") is not None else ""),
                        errors=_data.get("errors"),
                    ))
                c.execute(
                    "SELECT status FROM agent_tasks "
                    "WHERE runtime_id=? ORDER BY completed_at DESC LIMIT 1",
                    (runtime_id,))
                last = c.fetchone()
                if last:
                    last_status = last[0] or ""
                try:
                    placeholders = ",".join("?" for _ in zero_categories)
                    c.execute(
                        "SELECT COUNT(*) FROM agent_tasks "
                        "WHERE runtime_id=? AND created_at >= ? "
                        f"AND failure_category IN ({placeholders})",
                        (runtime_id, window, *zero_categories))
                    row = c.fetchone()
                    zero_delivery = int(row[0] or 0) if row else 0
                except Exception:
                    zero_delivery = 0
    except Exception as e:
        log.warning(f"health_scorer: snapshot_task_rows failed for runtime={runtime_id}: {e}")
        return [], "", 0
    return rows, last_status, zero_delivery


def _aggregate_task_rows(rows: list, decay: str, last_status: str = "",
                         zero_delivery: int = 0) -> dict:
    total = 0
    failed = 0
    completed = 0
    failed_effective = 0
    failed_platform = 0
    failed_platform_effective = 0
    consec = 0
    last_failure_at = ""
    last_failure_task_id = ""
    last_self_failure_at = ""

    def _is_failed(row):
        if row.status in ("failed", "timeout_failed"):
            return True
        if row.status == "completed":
            failure_info = ({"finish_reason": row.failure_category}
                            if row.failure_category else None)
            return not counts_as_success(
                status=row.status, exit_code=row.exit_code, errors=row.errors,
                result=row.result_text or "", failure_info=failure_info)
        return False

    from src.domains.runtime.engine.health import parse_dt
    _rows = []
    for raw in rows:
        row = _normalize_task_row(raw)
        _rows.append(row)
        if row.failure_category in _EXCLUDED_FAILURE_CATEGORIES:
            failed_platform += 1
            if row.completed_at and row.completed_at >= decay:
                failed_platform_effective += 1
            continue
        total += 1
        if _is_failed(row):
            failed += 1
            if row.completed_at and row.completed_at >= decay:
                failed_effective += 1
            if row.completed_at:
                _ca_ts = parse_dt(row.completed_at)
                _ls_ts = parse_dt(last_self_failure_at) if last_self_failure_at else None
                if _ca_ts is not None and (_ls_ts is None or _ca_ts > _ls_ts):
                    last_self_failure_at = row.completed_at
        elif row.status == "completed":
            completed += 1
    for idx, row in enumerate(_rows):
        if idx >= 50:
            break
        if row.failure_category in _EXCLUDED_FAILURE_CATEGORIES:
            continue
        if _is_failed(row):
            if not last_failure_at and row.completed_at:
                last_failure_at = row.completed_at
                last_failure_task_id = row.task_id
            consec += 1
        else:
            break
    if last_failure_at:
        from src.domains.runtime.engine.health import parse_dt
        ts = parse_dt(last_failure_at)
        if ts is not None and (time.time() - ts) > _FAILURE_DECAY_HOURS * 3600:
            consec = 0
    return {
        "total": total,
        "failed": failed,
        "completed": completed,
        "failed_effective": failed_effective,
        "failed_platform": failed_platform,
        "failed_platform_effective": failed_platform_effective,
        "consecutive_failures": consec,
        "last_failure_at": last_failure_at,
        "last_failure_task_id": last_failure_task_id,
        "last_self_failure_at": last_self_failure_at,
        "last_status": last_status or "",
        "zero_delivery": int(zero_delivery or 0),
    }


def _fetch_task_stats(runtime_id: int) -> dict:
    window = _to_sql_utc(_effective_window_start(runtime_id))
    decay = _decay_start()
    rows, last_status, zero_delivery = _snapshot_task_rows(runtime_id, window)
    stats = _aggregate_task_rows(rows, decay, last_status=last_status,
                                 zero_delivery=zero_delivery)
    stats["window_start"] = window
    return stats


def _heartbeat_state(runtime_id: int) -> dict:
    from src.domains.runtime.engine.health import (
        PROBE_FAILURE_STATUSES,
        parse_dt,
    )
    try:
        with _lock():
            c = _db().cursor()
            try:
                c.execute(
                    "SELECT credential_id, status, last_seen_at, healthy, installed, "
                    "probe_status, COALESCE(probe_fail_count,0), "
                    "COALESCE(probe_reason,''), COALESCE(probe_error,'') "
                    "FROM agent_runtimes WHERE id=?",
                    (runtime_id,))
            except Exception:
                try:
                    c.execute(
                        "SELECT credential_id, status, last_seen_at, healthy, installed, "
                        "probe_status FROM agent_runtimes WHERE id=?",
                        (runtime_id,))
                except Exception:
                    c.execute(
                        "SELECT credential_id, status, last_seen_at "
                        "FROM agent_runtimes WHERE id=?",
                        (runtime_id,))
            row = c.fetchone()
        if not row:
            return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}
        credential_id = row[0] or 0
        status = (row[1] or "") if row[1] is not None else ""
        last_seen_at = row[2]
        if len(row) > 3:
            healthy = row[3]
            installed = row[4] if len(row) > 4 else None
            probe_status = row[5] if len(row) > 5 else None
        else:
            healthy, installed, probe_status = 1, None, None
        probe_fail_count = row[6] if len(row) > 6 else None
        probe_reason = (row[7] or "") if len(row) > 7 else ""
        probe_error = (row[8] or "") if len(row) > 8 else ""
        probe_status_norm = (probe_status or "").strip().lower()
        concurrent = _is_concurrent_occupied(probe_status_norm, probe_reason, probe_error)
        probe_failed = probe_status_norm in PROBE_FAILURE_STATUSES or concurrent
        if probe_fail_count is None:
            transient = False
        else:
            transient = (probe_failed and not concurrent
                         and int(probe_fail_count) < _HEARTBEAT_PROBE_TRANSIENT_FAILS)

        def _degraded(reason: str) -> dict:
            return {"alive": True, "state": "degraded", "reason": reason}

        if credential_id == 0:
            if len(row) <= 3:
                ok = status == "online"
                return {"alive": ok, "state": "online" if ok else "offline",
                        "reason": "" if ok else "heartbeat_lost"}
            if installed is not None and not installed:
                return {"alive": False, "state": "offline", "reason": "probe_failed"}
            if (healthy if healthy is not None else 0) != 1:
                return {"alive": False, "state": "offline", "reason": "probe_failed"}
            if probe_failed:
                if concurrent:
                    return _degraded(_PROBE_CONCURRENT_STATUS)
                if transient:
                    return _degraded("probe_transient")
                return {"alive": False, "state": "offline", "reason": "probe_failed"}
            return {"alive": True, "state": "online", "reason": ""}

        if status not in ("online", "active"):
            return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}
        if (healthy if healthy is not None else 0) != 1:
            return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}
        ts = parse_dt(last_seen_at or "")
        if ts is None:
            return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}
        if (_utcnow().timestamp() - ts) > _heartbeat_stale_threshold():
            return {"alive": False, "state": "offline", "reason": "heartbeat_expired"}
        if probe_failed:
            if concurrent:
                return _degraded(_PROBE_CONCURRENT_STATUS)
            if transient:
                return _degraded("probe_transient")
            return {"alive": False, "state": "offline", "reason": "probe_failed"}
        return {"alive": True, "state": "online", "reason": ""}
    except Exception as e:
        log.warning(f"health_scorer: fetch_heartbeat failed for runtime={runtime_id}: {e}")
        return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}


def _fetch_heartbeat(runtime_id: int) -> bool:
    return bool(_heartbeat_state(runtime_id).get("alive"))


def _derive_health_flag(data: dict) -> dict:
    if data.get("heartbeat_alive") is False:
        return {"health_abnormal": True, "health_reason": "heartbeat_lost"}
    total = data.get("total_tasks")
    cf = int(data.get("consecutive_failures") or 0)
    if (total is None or int(total) >= _MIN_SAMPLES) and cf >= _MAX_CONSECUTIVE_FAILURES:
        return {"health_abnormal": True, "health_reason": "consecutive_failures"}
    if int(data.get("health_score") or 0) < _HEALTH_THRESHOLD:
        return {"health_abnormal": True, "health_reason": "low_score"}
    return {"health_abnormal": False, "health_reason": ""}


_PROBE_EVIDENCE_TTL_SECONDS = PROBE_EVIDENCE_TTL_SECONDS_SHARED


def _probe_evidence_streak(runtime_id: int) -> int:
    try:
        from src.domains.runtime.engine.health import parse_dt
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            row = c.execute(
                "SELECT COALESCE(probe_ok_streak,0), probe_last, credential_id "
                "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        if not row:
            return 0
        streak = int(row[0] or 0)
        if streak < 1:
            return 0
        try:
            credential_id = int(row[2] or 0)
        except (TypeError, ValueError):
            credential_id = 0
        if credential_id == 0:
            return streak
        last = parse_dt(row[1]) if row[1] else None
        if last is None:
            return 0
        if (time.time() - last) <= _PROBE_EVIDENCE_TTL_SECONDS:
            return streak
        return 0
    except Exception as e:
        log.debug(f"health: read probe evidence failed for {runtime_id}: {e}")
        return 0


def _stall_stats(runtime_id: int) -> dict:
    out = {"stall_requeues_recent": 0, "stall_finalized_recent": 0}
    try:
        from src.domains.runtime.engine.transient_retry import parse_task_errors
        window = _to_sql_utc(_effective_window_start(runtime_id))
        with lock_owner(f"health:stall:{runtime_id}"):
            with _snapshot_read_lock():
                c = _db().cursor()
                c.execute(
                    "SELECT errors FROM agent_tasks "
                    "WHERE runtime_id=? AND created_at >= ?",
                    (runtime_id, window))
                rows = list(c.fetchall() or [])
        for (raw,) in rows:
            codes = {e.get("error_code") for e in parse_task_errors(raw) if isinstance(e, dict)}
            if not any(str(_c or "").startswith("NO_PROGRESS") for _c in codes):
                continue
            if "NO_PROGRESS_REQUEUE" in codes:
                out["stall_requeues_recent"] += 1
            if codes & {"NO_PROGRESS_FAILED", "NO_PROGRESS_EXHAUSTED"}:
                out["stall_finalized_recent"] += 1
    except Exception as e:
        log.debug(f"health_scorer: stall stats unavailable for runtime={runtime_id}: {e}")
    return out


def _session_fields(runtime_id: int) -> dict:
    try:
        from src.domains.runtime.engine import session_guard
        return session_guard.session_state(runtime_id)
    except Exception as e:
        log.debug(f"health_scorer: session state unavailable for runtime={runtime_id}: {e}")
        return {}



_SANDBOX_AUTO_RESET_QUIET_DEFAULT_MINUTES = 30.0
try:
    _SANDBOX_AUTO_RESET_QUIET_MINUTES = float(os.environ.get(
        "HEALTH_SANDBOX_AUTO_RESET_QUIET_MINUTES",
        str(_SANDBOX_AUTO_RESET_QUIET_DEFAULT_MINUTES)))
except (TypeError, ValueError):
    _SANDBOX_AUTO_RESET_QUIET_MINUTES = _SANDBOX_AUTO_RESET_QUIET_DEFAULT_MINUTES

_sandbox_auto_reset_total = None
try:
    from prometheus_client import Counter as _PC_AUTO_RESET
    from src.domains.insight import public as _obs_public_auto_reset
    _sandbox_auto_reset_total = _PC_AUTO_RESET(
        "grape_runtime_sandbox_health_auto_reset_total",
        "sandbox engine health auto-reset events by health reason (issue #4848)",
        ["reason"], registry=_obs_public_auto_reset.prometheus_registry())
except Exception as _e:
    _sandbox_auto_reset_total = None
    log.warning(f"sandbox health auto-reset counter unavailable: {type(_e).__name__}: {_e}")


_HEALTH_TRANSITION_ANCHOR = "_grape_runtime_health_transition_total"
_RECALC_ANCHOR = "_grape_runtime_machine_health_recalc_total"
_health_transition_total = None
_health_recalc_total = None


try:
    _health_transition_total = _obs_counter_mod.register(
        _HEALTH_TRANSITION_ANCHOR,
        "grape_runtime_health_transition_total",
        "runtime health score/degraded transitions by event and reason (issue #7470)",
        ["event", "reason"])
except Exception as _e:
    _health_transition_total = None
    log.warning(f"health transition counter unavailable: {type(_e).__name__}: {_e}")

try:
    _health_recalc_total = _obs_counter_mod.register(
        _RECALC_ANCHOR,
        "grape_runtime_machine_health_recalc_total",
        "forced runtime health recalc calls by outcome (issue #7470)",
        ["outcome"])
except Exception as _e:
    _health_recalc_total = None
    log.warning(f"machine health recalc counter unavailable: {type(_e).__name__}: {_e}")


def metrics_health_transition(event: str, reason: str) -> None:
    _obs_counter_mod.increment(
        _health_transition_total, event=event, reason=reason or "unknown")


def metrics_machine_health_recalc(outcome: str) -> None:
    _obs_counter_mod.increment(_health_recalc_total, outcome=outcome or "unknown")


def _sandbox_auto_reset_enabled() -> bool:
    _v = str(os.environ.get("HEALTH_SANDBOX_AUTO_RESET", "1")).strip().lower()
    return _v not in ("0", "false", "off", "no")


def _sandbox_auto_reset_quiet_seconds() -> float:
    try:
        minutes = float(os.environ.get(
            "HEALTH_SANDBOX_AUTO_RESET_QUIET_MINUTES",
            str(_SANDBOX_AUTO_RESET_QUIET_MINUTES)))
    except (TypeError, ValueError):
        minutes = _SANDBOX_AUTO_RESET_QUIET_MINUTES
    if minutes <= 0:
        minutes = _SANDBOX_AUTO_RESET_QUIET_DEFAULT_MINUTES
    return minutes * 60.0


def _is_sandbox_runtime(runtime_id: int) -> bool:
    try:
        with _lock():
            c = _db().cursor()
            c.execute(
                "SELECT COALESCE(runtime_type,''), COALESCE(runtime_info,'') "
                "FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"health_scorer: sandbox type read failed for {runtime_id}: {e}")
        return False
    if not row:
        return False
    if str(row[0] or "").strip().lower() in ("sandbox", "cloud"):
        return True
    raw = row[1]
    info = raw
    if isinstance(raw, str):
        try:
            info = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return False
    if not isinstance(info, dict):
        return False
    return bool(info.get("provider_id") or info.get("platform") or info.get("template_id"))


def _sandbox_auto_reset_gate(runtime_id: int, stats: dict, heartbeat_alive: bool,
                             blocked: bool) -> bool:
    if not heartbeat_alive or not blocked:
        return False
    if not _sandbox_auto_reset_enabled():
        return False
    if not _is_sandbox_runtime(runtime_id):
        return False
    quiet = _sandbox_auto_reset_quiet_seconds()
    now = time.time()
    from src.domains.runtime.engine.health import parse_dt
    _last_self_raw = stats.get("last_self_failure_at") or ""
    _last_self = parse_dt(_last_self_raw) if _last_self_raw else None
    if _last_self is not None and (now - _last_self) < quiet:
        return False
    return True


def _write_auto_reset(runtime_id: int, stats: dict, score: int,
                      probe_streak: int, reason: str) -> str:
    quiet = _sandbox_auto_reset_quiet_seconds()
    now = time.time()
    from src.domains.runtime.engine.health import parse_dt
    _last_self_raw = stats.get("last_self_failure_at") or ""
    reset_at = _utcnow().isoformat()
    prev = ""
    name = ""
    try:
        with lock_owner(f"health:auto_reset:{runtime_id}"):
            with _lock():
                c = _db().cursor()
                c.execute("SELECT COALESCE(health_reset_at,''), COALESCE(name,'') "
                          "FROM agent_runtimes WHERE id=?", (runtime_id,))
                row = c.fetchone()
                if not row:
                    return ""
                prev, name = str(row[0] or ""), str(row[1] or "")
                _prev_ts = parse_dt(prev) if prev else None
                if _prev_ts is not None and (now - _prev_ts) < quiet:
                    return ""
                c.execute("UPDATE agent_runtimes SET health_reset_at=? WHERE id=?",
                          (reset_at, runtime_id))
                try:
                    c.execute(
                        "INSERT INTO grape_t_engine_lifecycle_audit "
                        "(runtime_id, runtime_name, kind, scene_row_id, node_tag, detail, created_at) "
                        "VALUES (?,?,?,0,'',?,?)",
                        (runtime_id, name, "health_auto_reset",
                         json.dumps({
                             "reason": reason,
                             "health_score": int(score),
                             "threshold": _HEALTH_THRESHOLD,
                             "quiet_seconds": int(quiet),
                             "probe_ok_streak": int(probe_streak),
                             "last_self_failure_at": _last_self_raw,
                             "previous_reset_at": prev,
                         }, ensure_ascii=False),
                         reset_at))
                except Exception as _ae:
                    log.warning("health_scorer: sandbox auto reset audit insert failed "
                                f"runtime={runtime_id}: {_ae}")
                _db().commit()
    except Exception as e:
        try:
            _db().rollback()
        except Exception as _re:
            log.debug(f"health_scorer: rollback after sandbox auto reset failure failed: {_re}")
        log.warning(f"health_scorer: sandbox auto reset write failed for runtime={runtime_id}: {e}")
        return ""
    if _sandbox_auto_reset_total is not None:
        try:
            _sandbox_auto_reset_total.labels(reason=reason or "unknown").inc()
        except Exception as _me:
            log.warning(f"health_scorer: sandbox auto reset metric failed: {_me}")
    log.info(f"[SANDBOX_AUTO_RESET] health_scorer: runtime={runtime_id} auto-reset "
             f"health_reset_at={reset_at} (score={score} < threshold={_HEALTH_THRESHOLD}, "
             f"reason={reason or 'unknown'}, quiet={int(quiet)}s, "
             f"probe_ok_streak={int(probe_streak)}, last_self_failure_at={_last_self_raw or '-'})")
    return reset_at


def _maybe_auto_reset_sandbox(runtime_id: int, stats: dict, heartbeat_alive: bool,
                              score: int, blocked: bool, probe_streak: int,
                              reason: str) -> str:
    if not _sandbox_auto_reset_gate(runtime_id, stats, heartbeat_alive, blocked):
        return ""
    return _write_auto_reset(runtime_id, stats, score, probe_streak, reason)


def _stats_caliber_fields(window_start: str = "") -> dict:
    return {
        "stats_window_days": _WINDOW_DAYS,
        "stats_window_start": window_start or _to_sql_utc(_window_start()),
        "counted_statuses": list(_COUNTED_STATUSES),
        "excluded_failure_categories": list(_EXCLUDED_FAILURE_CATEGORIES),
    }


def _log_health_transition(runtime_id: int, data: dict) -> None:
    with _cache_lock:
        prev = dict(_cache.get(runtime_id, {}).get("data") or {})
    if not prev:
        return
    try:
        prev_score = int(prev.get("health_score") or 0)
        new_score = int(data.get("health_score") or 0)
        prev_degraded = bool(prev.get("health_degraded"))
        new_degraded = bool(data.get("health_degraded"))
    except (TypeError, ValueError):
        return
    if prev_score > 0 and new_score == 0:
        event = "health_zeroed"
    elif prev_score == 0 and new_score > 0:
        event = "health_recovered"
    elif prev_degraded != new_degraded:
        event = "health_degraded" if new_degraded else "health_degraded_cleared"
    else:
        return
    _reason = (data.get("health_degrade_reason")
               or data.get("health_reason") or "")
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.health.transition", {
            "runtime_id": runtime_id,
            "event": event,
            "reason": _reason or "unknown",
            "prev_score": prev_score,
            "new_score": new_score,
    }), feature_profile({"feature": "runtime.health", "operation": "transition"}):
        log.warning("runtime_health_transition: " + json.dumps({
            "event": event,
            "runtime_id": runtime_id,
            "prev_score": prev_score,
            "new_score": new_score,
            "reason": _reason,
            "heartbeat_alive": bool(data.get("heartbeat_alive")),
        }, ensure_ascii=False))
        metrics_health_transition(event, _reason)


def _compute_and_persist(runtime_id: int) -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.health.compute", {"runtime_id": runtime_id}), \
            feature_profile({"feature": "runtime.health", "operation": "compute"}):
        return _compute_and_persist_impl(runtime_id)


def _compute_and_persist_impl(runtime_id: int) -> dict:
    stats = _fetch_task_stats(runtime_id)
    _hb_state = _heartbeat_state(runtime_id)
    heartbeat_alive = bool(_hb_state.get("alive"))
    _probe_streak = 0
    try:
        _probe_streak = _probe_evidence_streak(runtime_id)
        if _probe_streak >= 1 and int(stats.get("consecutive_failures") or 0) > 0:
            _orig = int(stats.get("consecutive_failures") or 0)
            stats["consecutive_failures"] = 0
            stats["consecutive_failures_raw"] = _orig
            log.info(f"health: runtime={runtime_id} probe_ok_streak={_probe_streak} "
                     f"→ task-level consecutive_failures {_orig} treated as 0 (claim deadlock breaker)")
    except Exception as _pe:
        log.warning(f"health_scorer: probe streak override skipped for {runtime_id}: {_pe}")
    failed_effective = stats.get("failed_effective")
    if failed_effective is None:
        failed_effective = stats["failed"]
    if heartbeat_alive:
        score = _compute_health_score(
            stats["total"], failed_effective, stats["consecutive_failures"])
    else:
        score = 0
    _flag = _derive_health_flag({
        "heartbeat_alive": heartbeat_alive,
        "total_tasks": stats["total"],
        "consecutive_failures": stats["consecutive_failures"],
        "health_score": score,
    })
    _auto_reset_at = ""
    try:
        _auto_reset_at = _maybe_auto_reset_sandbox(
            runtime_id, stats, heartbeat_alive, score,
            bool(_flag.get("health_abnormal")), _probe_streak,
            str(_flag.get("health_reason") or ""))
    except Exception as _ae:
        log.warning(f"health: sandbox auto reset skipped for {runtime_id}: {_ae}")
    if _auto_reset_at:
        stats = _fetch_task_stats(runtime_id)
        if _probe_streak >= 1 and int(stats.get("consecutive_failures") or 0) > 0:
            _orig = int(stats.get("consecutive_failures") or 0)
            stats["consecutive_failures"] = 0
            stats["consecutive_failures_raw"] = _orig
        failed_effective = stats.get("failed_effective")
        if failed_effective is None:
            failed_effective = stats["failed"]
        if heartbeat_alive:
            score = _compute_health_score(
                stats["total"], failed_effective, stats["consecutive_failures"])
        else:
            score = 0
    data = {
        "runtime_id": runtime_id,
        "health_score": score,
        "total_tasks": stats["total"],
        "failed_tasks": stats["failed"],
        "failed_tasks_effective": int(failed_effective),
        "failed_platform_tasks": int(stats.get("failed_platform") or 0),
        "failed_platform_tasks_effective": int(stats.get("failed_platform_effective") or 0),
        "last_self_failure_at": stats.get("last_self_failure_at", ""),
        "health_auto_reset_at": _auto_reset_at,
        "completed_tasks": stats["completed"],
        "zero_delivery_tasks": int(stats.get("zero_delivery") or 0),
        "consecutive_failures": stats["consecutive_failures"],
        "failure_rate": round(stats["failed"] / stats["total"], 4) if stats["total"] > 0 else 0.0,
        "last_status": stats["last_status"],
        "last_failure_at": stats.get("last_failure_at", ""),
        "last_failure_task_id": stats.get("last_failure_task_id", ""),
        "heartbeat_alive": heartbeat_alive,
        "window_days": _WINDOW_DAYS,
        "failure_decay_hours": _FAILURE_DECAY_HOURS,
        "updated_at": _utcnow().isoformat(),
    }
    data.update(_stats_caliber_fields(stats.get("window_start", "")))
    data.update(_derive_health_flag(data))
    data["health_degraded"] = _hb_state.get("state") == "degraded"
    data["health_degrade_reason"] = _hb_state.get("reason", "") if data["health_degraded"] else ""
    data.update(_session_fields(runtime_id))
    _log_health_transition(runtime_id, data)
    _plat = int(stats.get("failed_platform") or 0)
    if _plat > 0:
        with _cache_lock:
            _prev_plat = (_cache.get(runtime_id, {}).get("data") or {}).get(
                "failed_platform_tasks")
        if _prev_plat != _plat:
            log.info(f"health_scorer: runtime={runtime_id} platform-side failures excluded={_plat} "
                     f"(effective={data['failed_platform_tasks_effective']}), "
                     f"self_failures_effective={failed_effective}")
    data.update(_stall_stats(runtime_id))
    with _cache_lock:
        _cache[runtime_id] = {
            "score": score,
            "data": data,
            "expires": time.time() + _CACHE_TTL,
        }
    _persist_score(data)
    return data


def _persist_score(data: dict):
    try:
        with lock_owner(f"health:persist:{data['runtime_id']}"):
            with _lock():
                c = _db().cursor()
                try:
                    c.execute(
                        "INSERT OR REPLACE INTO runtime_health_scores "
                        "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                        "consecutive_failures, failure_rate, last_status, window_days, updated_at, "
                        "failed_tasks_effective, last_failure_at, zero_delivery_tasks) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (data["runtime_id"], data["health_score"], data["total_tasks"],
                         data["failed_tasks"], data["completed_tasks"],
                         data["consecutive_failures"], data["failure_rate"],
                         data["last_status"], data["window_days"], data["updated_at"],
                         data.get("failed_tasks_effective", 0),
                         data.get("last_failure_at", ""),
                         int(data.get("zero_delivery_tasks") or 0)))
                except Exception:
                    c.execute(
                        "INSERT OR REPLACE INTO runtime_health_scores "
                        "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                        "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (data["runtime_id"], data["health_score"], data["total_tasks"],
                         data["failed_tasks"], data["completed_tasks"],
                         data["consecutive_failures"], data["failure_rate"],
                         data["last_status"], data["window_days"], data["updated_at"]))
                _db().commit()
    except Exception as e:
        log.warning(f"health_scorer: persist_score failed for runtime={data['runtime_id']}: {e}")



_SCORE_READ_COLS = (
    "health_score", "total_tasks", "failed_tasks", "completed_tasks",
    "consecutive_failures", "failure_rate", "last_status", "window_days",
    "updated_at", "failed_tasks_effective", "last_failure_at",
    "zero_delivery_tasks",
)
_SCORE_READ_COLS_LEGACY = (
    "health_score", "total_tasks", "failed_tasks", "completed_tasks",
    "consecutive_failures", "failure_rate", "last_status", "window_days",
    "updated_at",
)
_LEGACY_READ_TTL_SECONDS = 300
_legacy_read_until = 0.0
_legacy_read_lock = threading.Lock()


def _is_missing_column_error(e: BaseException) -> bool:
    args = getattr(e, "args", None)
    if args and isinstance(args[0], int) and args[0] == 1054:
        return True
    text = str(e).lower()
    return "unknown column" in text or "no such column" in text


def _legacy_read_active() -> bool:
    with _legacy_read_lock:
        return time.time() < _legacy_read_until


def _mark_legacy_read(reason: str) -> None:
    global _legacy_read_until
    with _legacy_read_lock:
        if time.time() < _legacy_read_until:
            return
        _legacy_read_until = time.time() + _LEGACY_READ_TTL_SECONDS
    log.warning(
        f"health_scorer: runtime_health_scores missing column, degrade to legacy "
        f"column set for {_LEGACY_READ_TTL_SECONDS}s ({reason})")


def _score_row_to_dict(runtime_id: int, row, cols=_SCORE_READ_COLS,
                       session: dict | None = None) -> dict:
    raw = dict(zip(cols, row))
    data = {
        "runtime_id": runtime_id,
        "health_score": raw.get("health_score"),
        "total_tasks": raw.get("total_tasks"),
        "failed_tasks": raw.get("failed_tasks"),
        "completed_tasks": raw.get("completed_tasks"),
        "consecutive_failures": raw.get("consecutive_failures"),
        "failure_rate": raw.get("failure_rate"),
        "last_status": raw.get("last_status") or "",
        "heartbeat_alive": None,
        "window_days": raw.get("window_days"),
        "updated_at": raw.get("updated_at") or "",
        "failed_tasks_effective": int(raw.get("failed_tasks_effective") or 0),
        "last_failure_at": raw.get("last_failure_at") or "",
        "last_failure_task_id": "",
        "zero_delivery_tasks": int(raw.get("zero_delivery_tasks") or 0),
    }
    data.update(_stats_caliber_fields())
    data.update(_derive_health_flag(data))
    data.update(session if session else _session_fields(runtime_id))
    return data


def get_health_score(runtime_id: int, force_refresh: bool = False,
                     allow_compute: bool = True) -> dict | None:
    if not runtime_id:
        return _empty_score(0)
    if not force_refresh:
        _use_legacy = _legacy_read_active()
        _cols = _SCORE_READ_COLS_LEGACY if _use_legacy else _SCORE_READ_COLS
        try:
            with _lock():
                c = _db().cursor()
                c.execute(
                    "SELECT " + ", ".join(_cols) +
                    " FROM runtime_health_scores WHERE runtime_id=?",
                    (runtime_id,))
                row = c.fetchone()
            if row:
                return _score_row_to_dict(runtime_id, row, _cols)
        except Exception as e:
            if _is_missing_column_error(e):
                if _use_legacy:
                    log.warning(f"health_scorer: legacy read_score failed for "
                                f"runtime={runtime_id}: {e}")
                else:
                    _alarm_missing_columns("error", "读路径降级为旧列集读档")
                    _mark_legacy_read(f"runtime={runtime_id}: {e}")
                    try:
                        with _lock():
                            c = _db().cursor()
                            c.execute(
                                "SELECT " + ", ".join(_SCORE_READ_COLS_LEGACY) +
                                " FROM runtime_health_scores WHERE runtime_id=?",
                                (runtime_id,))
                            _old_row = c.fetchone()
                        if _old_row:
                            return _score_row_to_dict(
                                runtime_id, _old_row, _SCORE_READ_COLS_LEGACY)
                    except Exception as e2:
                        log.warning(f"health_scorer: legacy read_score failed for "
                                    f"runtime={runtime_id}: {e2}")
            elif not _alarm_missing_columns("error", "读路径降级为现算"):
                log.warning(f"health_scorer: read_score failed for runtime={runtime_id}: {e}")
    if not allow_compute:
        return None
    return _compute_and_persist(runtime_id)


def get_health_scores(runtime_ids: list[int], force_refresh: bool = False) -> dict[int, dict]:
    from src.domains.runtime.engine.session_guard import (
        normalize_runtime_ids, session_states,
    )

    ids = normalize_runtime_ids(runtime_ids)
    if not ids:
        return {}
    if force_refresh:
        return {rid: get_health_score(rid, force_refresh=True) for rid in ids}
    session_map = {}
    try:
        session_map = session_states(ids) or {}
    except Exception as e:
        log.warning(f"health_scorer: bulk session read skipped for {len(ids)} ids: {e}")

    _use_legacy = _legacy_read_active()
    cols = _SCORE_READ_COLS_LEGACY if _use_legacy else _SCORE_READ_COLS
    marks = ",".join("?" * len(ids))

    def _fetch(use_cols):
        q = ("SELECT runtime_id, " + ", ".join(use_cols) +
             " FROM runtime_health_scores WHERE runtime_id IN (" + marks + ")")
        with _lock():
            c = _db().cursor()
            c.execute(q, tuple(ids))
            return {int(r[0]): tuple(r[1:]) for r in (c.fetchall() or [])}

    rows = {}
    try:
        rows = _fetch(cols)
    except Exception as e:
        if _is_missing_column_error(e):
            if _use_legacy:
                log.warning(f"health_scorer: legacy bulk read failed: {e}")
            else:
                _mark_legacy_read(f"bulk health read: {e}")
                cols = _SCORE_READ_COLS_LEGACY
                try:
                    rows = _fetch(cols)
                except Exception as e2:
                    log.warning(f"health_scorer: legacy bulk read failed: {e2}")
        else:
            log.warning(f"health_scorer: bulk read failed: {e}")

    result = {}
    for rid in ids:
        row = rows.get(rid)
        if row is None:
            result[rid] = get_health_score(rid) or _empty_score(rid)
            continue
        sess = session_map.get(rid) if isinstance(session_map, dict) else None
        result[rid] = _score_row_to_dict(rid, row, cols,
                                         session=sess if isinstance(sess, dict) else None)
    return result


def is_healthy(runtime_id: int, threshold: int | None = None,
               force_refresh: bool = False) -> bool:
    if not runtime_id:
        return True
    _thr = threshold if threshold is not None else _HEALTH_THRESHOLD
    data = get_health_score(runtime_id, force_refresh=force_refresh)
    if not isinstance(data, dict):
        return True
    if "heartbeat_alive" in data and data.get("heartbeat_alive") is None:
        alive = _fetch_heartbeat(runtime_id)
        if not alive:
            return False
        if int(data.get("health_score") or 0) < _thr and _score_row_stale(
                data.get("updated_at")):
            fresh = get_health_score(runtime_id, force_refresh=True)
            if isinstance(fresh, dict):
                data = fresh
            if not data.get("heartbeat_alive"):
                return False
    _total = data.get("total_tasks")
    if _total is None or _total >= _MIN_SAMPLES:
        if int(data.get("consecutive_failures") or 0) >= _MAX_CONSECUTIVE_FAILURES:
            return False
    return int(data.get("health_score") or 0) >= _thr


def _score_row_stale(updated_at) -> bool:
    from src.domains.runtime.engine.health import parse_dt
    ts = parse_dt(updated_at) if updated_at else None
    if ts is None:
        return True
    try:
        return (time.time() - ts) > _heartbeat_stale_threshold()
    except (TypeError, ValueError, OverflowError):
        return True


def filter_healthy(runtime_ids: list[int], threshold: int | None = None,
                   force_refresh: bool = False) -> list[int]:
    if not runtime_ids:
        return list(runtime_ids)
    healthy = [rid for rid in runtime_ids if is_healthy(rid, threshold, force_refresh)]
    return healthy


def best_fallback(runtime_ids: list[int], force_refresh: bool = False) -> int | None:
    if not runtime_ids:
        return None
    scores = get_health_scores(runtime_ids, force_refresh=force_refresh)
    if not scores:
        return None
    best_rid = max(scores.keys(), key=lambda rid: scores[rid]["health_score"])
    return best_rid


def filter_or_fallback(runtime_ids: list[int], threshold: int | None = None,
                       force_refresh: bool = False) -> list[int]:
    if not runtime_ids:
        return list(runtime_ids)
    healthy = filter_healthy(runtime_ids, threshold, force_refresh)
    if healthy:
        return healthy
    best_rid = best_fallback(runtime_ids, force_refresh=force_refresh)
    if best_rid is not None:
        log.info(f"health_scorer: all candidates unhealthy, fallback to best={best_rid}")
        return [best_rid]
    return list(runtime_ids)


def invalidate_cache(runtime_id: int = 0):
    with _cache_lock:
        if runtime_id:
            _cache.pop(runtime_id, None)
        else:
            _cache.clear()


def reset_health(runtime_id: int) -> dict | None:
    if not runtime_id:
        return None
    reset_at = _utcnow().isoformat()
    try:
        with _lock():
            c = _db().cursor()
            c.execute(
                "UPDATE agent_runtimes SET health_reset_at=? WHERE id=?",
                (reset_at, runtime_id))
            _db().commit()
    except Exception as e:
        log.warning(f"health_scorer: reset_health failed for runtime={runtime_id}: {e}")
        return None
    invalidate_cache(runtime_id)
    log.info(f"health_scorer: health reset for runtime={runtime_id} reset_at={reset_at}")
    data = get_health_score(runtime_id, force_refresh=True)
    if data:
        data["health_reset_at"] = reset_at
    return data


def _empty_score(runtime_id: int) -> dict:
    data = {
        "runtime_id": runtime_id,
        "health_score": 100,
        "total_tasks": 0,
        "failed_tasks": 0,
        "failed_tasks_effective": 0,
        "completed_tasks": 0,
        "zero_delivery_tasks": 0,
        "consecutive_failures": 0,
        "failure_rate": 0.0,
        "last_status": "",
        "last_failure_at": "",
        "heartbeat_alive": True,
        "window_days": _WINDOW_DAYS,
        "failure_decay_hours": _FAILURE_DECAY_HOURS,
        "updated_at": _utcnow().isoformat(),
    }
    data.update(_stats_caliber_fields())
    data.update(_derive_health_flag(data))
    data.update(_session_fields(runtime_id))
    return data


def record_task_completion(runtime_id: int, status: str):
    if runtime_id:
        try:
            _compute_and_persist(runtime_id)
        except Exception as e:
            log.warning(f"health_scorer: record_task_completion failed for runtime={runtime_id}: {e}")
            invalidate_cache(runtime_id)



def get_all_health_scores(force_refresh: bool = False) -> list[dict]:
    try:
        with _lock():
            c = _db().cursor()
            c.execute("SELECT id FROM agent_runtimes ORDER BY id")
            rids = [r[0] for r in c.fetchall()]
    except Exception as e:
        log.warning(f"health_scorer: get_all_health_scores failed: {e}")
        return []
    scores = get_health_scores(rids, force_refresh=force_refresh)
    return [scores[rid] for rid in rids if rid in scores]



_REFRESH_INTERVAL = int(os.environ.get("HEALTH_REFRESH_INTERVAL", "60"))
_refresh_thread: threading.Thread | None = None
_refresh_stop = threading.Event()


def _refresh_all_loop():
    log.info(f"health_scorer: refresh loop started (interval={_REFRESH_INTERVAL}s)")
    while not _refresh_stop.is_set():
        if _refresh_stop.wait(_REFRESH_INTERVAL):
            break
        try:
            with lock_owner("health:refresh:ids"):
                with _lock():
                    c = _db().cursor()
                    c.execute("SELECT id FROM agent_runtimes ORDER BY id")
                    rids = [r[0] for r in c.fetchall()]
            stale = 0
            for rid in rids:
                try:
                    with _cache_lock:
                        old = _cache.get(rid, {}).get("data", {}).get("health_score")
                    data = _compute_and_persist(rid)
                    if old is not None and data["health_score"] != old:
                        log.info(f"health_scorer: refresh rid={rid} score {old} -> {data['health_score']}")
                    if data["health_score"] == 0 and data["heartbeat_alive"] is False:
                        stale += 1
                except Exception as e:
                    log.warning(f"health_scorer: refresh failed for rid={rid}: {e}")
            if stale:
                log.info(f"health_scorer: refresh loop done, {stale}/{len(rids)} engine(s) offline")
        except Exception as e:
            log.warning(f"health_scorer: refresh loop error: {e}")
    log.info("health_scorer: refresh loop stopped")


def start_health_refresh_scheduler():
    global _refresh_thread
    if _refresh_thread and _refresh_thread.is_alive():
        return
    _refresh_stop.clear()
    _refresh_thread = threading.Thread(target=_refresh_all_loop, daemon=True)
    _refresh_thread.start()


def stop_health_refresh_scheduler():
    _refresh_stop.set()
    if _refresh_thread:
        _refresh_thread.join(timeout=5)
