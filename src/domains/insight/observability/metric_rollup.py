"""观测指标 rollup。

数值来源（Issue #4921 B2 台账）：
- FETCH_SLOW_SECONDS 默认 2.0s：来源=五源登记：<undecided: 缺生产 rollup 取数耗时分布实测>；待决策占位，非最终策略值；env GRAPE_OBS_METRIC_FETCH_SLOW_SECONDS 可覆盖。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.kernel.time_utils import normalize_event_time
from src.kernel.config import log
from src.domains.insight.observability.overview import _p95
from src.domains.runtime import public as _rt_timeout
_TIMEOUT_FAIL_SIGNATURE = _rt_timeout.timeout_fail_signature()

RES_MINUTE = "minute"
RES_HOUR = "hour"

MINUTE_RETENTION_DAYS = 7
HOUR_RETENTION_DAYS = 30

SUM_METRICS = ("task_enqueued", "task_done", "task_failed", "task_cancelled",
               "token_input", "token_output", "token_cache", "token_total",
               "engine_avail_online", "engine_avail_total",
               "task_timeout",
               "cascade_compensation")
RATE_METRICS = ("task_success_rate",)
AVG_METRICS = ("task_queue_wait_avg", "task_duration_avg")
P95_METRICS = ("task_queue_wait_p95", "task_duration_p95")
GAUGE_METRICS = ("runtimes_online",)
ALL_METRICS = SUM_METRICS + RATE_METRICS + AVG_METRICS + P95_METRICS + GAUGE_METRICS

DIM_GLOBAL = "global"

WINDOW_TEN_MIN_SEC = 600
HTTP_5XX_WINDOW_THRESHOLD = 1000
LOCK_HOLD_OVER_THRESHOLD_S = 120.0
LOCK_OVER_MIN_HITS = 3
FALLBACK_LOOKBACK_SEC = 6 * 3600

_LOCK_SAMPLES_PER_BUCKET = 5000


def _env_fetch_slow_seconds(default: float = 2.0) -> float:
    import os
    raw = (os.environ.get("GRAPE_OBS_METRIC_FETCH_SLOW_SECONDS") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


FETCH_SLOW_SECONDS = _env_fetch_slow_seconds()

_INCIDENT_WINDOWS_TABLE = "grape_t_obs_incident_windows"
_LOCK_BUCKETS: Dict[Tuple[str, str, str], List[float]] = {}
_HTTP5XX_BUCKETS: Dict[Tuple[str, str], List[float]] = {}


def floor_ten_min(ts: datetime) -> datetime:
    ts = ts.astimezone(timezone.utc)
    return ts.replace(minute=(ts.minute // 10) * 10, second=0, microsecond=0)


def _pct(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    vs = sorted(values)
    idx = max(0, min(len(vs) - 1, int(round(q * (len(vs) - 1)))))
    return round(vs[idx], 3)


def record_lock_hold_sample(sample: Dict[str, Any]) -> None:
    ts = _dt(sample.get("ts"))
    held = float(sample.get("held_s") or 0.0)
    if ts is None or held <= 0:
        return
    key = (_iso(floor_ten_min(ts)), str(sample.get("owner") or "-"),
           str(sample.get("service") or ""))
    vals = _LOCK_BUCKETS.get(key)
    if vals is None:
        vals = []
        _LOCK_BUCKETS[key] = vals
    if len(vals) < _LOCK_SAMPLES_PER_BUCKET:
        vals.append(held)


def observe_http_5xx_total(total: float, now: Optional[datetime] = None,
                           upstream: Optional[str] = None) -> None:
    now = now or _now()
    key = (_iso(floor_ten_min(now)), upstream or http_5xx_service())
    slot = _HTTP5XX_BUCKETS.get(key)
    v = float(total)
    if slot is None:
        _HTTP5XX_BUCKETS[key] = [v, v]
        return
    slot[0] = min(slot[0], v)
    slot[1] = max(slot[1], v)


def http_5xx_totals_now() -> Optional[float]:
    try:
        from src.domains.insight.observability import HTTP_REQUESTS_TOTAL
        c5x = 0
        for labels, counter in list(HTTP_REQUESTS_TOTAL._metrics.items()):
            st = str(labels[2]) if len(labels) > 2 else ""
            if st.startswith("5"):
                c5x += counter._value.get()
        return float(c5x)
    except Exception as e:
        log.debug(f"incident windows: http 5xx totals skipped: {e}")
        return None


def flush_closed_windows(now: Optional[datetime] = None) -> int:
    now = now or _now()
    cur = _iso(floor_ten_min(now))
    rows: List[Tuple[str, str, str, str, int, float, float, int]] = []
    closed_lock = [k for k in _LOCK_BUCKETS if k[0] < cur]
    for key in closed_lock:
        bucket, owner, service = key
        vals = _LOCK_BUCKETS.pop(key)
        rows.append((bucket, "lock_hold", owner, service, len(vals),
                     _pct(vals, 0.95), _pct(vals, 0.99),
                     sum(1 for v in vals if v >= LOCK_HOLD_OVER_THRESHOLD_S)))
    closed_http = [k for k in _HTTP5XX_BUCKETS if k[0] < cur]
    for key in closed_http:
        bucket, upstream = key
        slot = _HTTP5XX_BUCKETS.pop(key)
        cnt = int(max(0.0, slot[1] - slot[0]))
        rows.append((bucket, "http_5xx", "", upstream, cnt, 0.0, 0.0, 0))
    if not rows:
        return 0
    from src.kernel.owner_db import db_pair
    now_iso = _iso(now)
    import uuid as _uuid
    written = 0
    try:
        db, db_lock = db_pair("insight")
        with db_lock:
            c = db.cursor()
            for bucket, kind, owner, service, cnt, p95, p99, over in rows:
                c.execute(
                    "INSERT INTO grape_t_obs_incident_windows (id, bucket_start, kind, owner,"
                    " service, cnt, p95, p99, over_cnt, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(bucket_start, kind, owner, service) DO UPDATE SET"
                    " cnt=excluded.cnt, p95=excluded.p95, p99=excluded.p99,"
                    " over_cnt=excluded.over_cnt, updated_at=excluded.updated_at",
                    (_uuid.uuid4().hex, bucket, kind, owner, service, int(cnt),
                     float(p95), float(p99), int(over), now_iso))
                written += 1
            db.commit()
    except Exception as e:
        log.warning(f"incident windows flush failed (dropped {len(rows)} rows): {e}")
        return 0
    return written


def http_5xx_service() -> str:
    try:
        import os
        return ((os.environ.get("GRAPE_SERVICE_NAME")
                 or os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower() or "mgmt")
    except Exception:
        return "mgmt"


def sample_and_flush_http_5xx(now: Optional[datetime] = None) -> int:
    total = http_5xx_totals_now()
    if total is not None:
        observe_http_5xx_total(total, now=now)
    return flush_closed_windows(now=now)


def lock_hold_windows(start: datetime, end: datetime, owner: str = "",
                     service: str = "") -> List[Dict[str, Any]]:
    from src.kernel.owner_db import db_pair
    out: List[Dict[str, Any]] = []
    try:
        db, db_lock = db_pair("insight")
        sql = ("SELECT bucket_start, owner, service, cnt, p95, p99, over_cnt"
               f" FROM {_INCIDENT_WINDOWS_TABLE} WHERE kind='lock_hold'"
               " AND bucket_start >= ? AND bucket_start <= ?")
        params: List[Any] = [_iso(start), _iso(end)]
        if owner:
            sql += " AND owner=?"
            params.append(str(owner))
        if service:
            sql += " AND service=?"
            params.append(str(service))
        sql += " ORDER BY bucket_start, owner, service"
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(params))
            for b, o, s, cnt, p95, p99, over in c.fetchall():
                out.append({"bucket": b, "owner": o, "service": s, "cnt": int(cnt or 0),
                            "lock_hold_p95": round(float(p95 or 0), 3),
                            "lock_hold_p99": round(float(p99 or 0), 3),
                            "holds_over_threshold": int(over or 0)})
    except Exception as e:
        log.warning(f"incident windows lock query failed: {e}")
    return out


def http_5xx_windows(start: datetime, end: datetime,
                     service: str = "") -> List[Dict[str, Any]]:
    from src.kernel.owner_db import db_pair
    out: List[Dict[str, Any]] = []
    try:
        db, db_lock = db_pair("insight")
        sql = ("SELECT bucket_start, service, cnt"
               f" FROM {_INCIDENT_WINDOWS_TABLE} WHERE kind='http_5xx'"
               " AND bucket_start >= ? AND bucket_start <= ?")
        params: List[Any] = [_iso(start), _iso(end)]
        if service:
            sql += " AND service=?"
            params.append(str(service))
        sql += " ORDER BY bucket_start"
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(params))
            for b, s, cnt in c.fetchall():
                out.append({"bucket": b, "service": s, "cnt": int(cnt or 0)})
    except Exception as e:
        log.warning(f"incident windows http query failed: {e}")
    return out


def reset_incident_accumulators() -> None:
    _LOCK_BUCKETS.clear()
    _HTTP5XX_BUCKETS.clear()



RECENT_RECOMPUTE_MINUTES = 5
RECENT_RECOMPUTE_HOURS = 1

ROLLUP_LAG_ALERT_MINUTES = 10

_ACTIVITY_METRICS = (
    "task_enqueued", "task_done", "task_failed", "task_cancelled", "task_timeout",
    "token_input", "token_output", "token_cache", "token_total",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _dt(raw: Any) -> Optional[datetime]:
    s = normalize_event_time(raw)
    try:
        v = str(s or "").strip().replace("Z", "+00:00")
        if not v:
            return None
        d = datetime.fromisoformat(v)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def floor_bucket(ts: datetime, resolution: str) -> datetime:
    ts = ts.astimezone(timezone.utc)
    if resolution == RES_HOUR:
        return ts.replace(minute=0, second=0, microsecond=0)
    return ts.replace(second=0, microsecond=0)


def _repo_dim(repo_key: str) -> str:
    return f"repo:{repo_key}"



def rollup_available() -> bool:
    try:
        from src.kernel.owner_db import owner_available
        return owner_available("insight")
    except Exception as e:
        log.warning(f"obs rollup: availability check failed: {e}")
        return False


def latest_bucket(resolution: str = RES_MINUTE) -> Optional[datetime]:
    try:
        from src.kernel.owner_db import db_pair_strict
        db, db_lock = db_pair_strict("insight")
    except Exception as e:
        log.error(f"obs rollup: latest bucket read unavailable: {e}")
        return None
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT MAX(bucket_start) FROM obs_metric_rollup WHERE resolution=?",
                      (resolution,))
            row = c.fetchone()
        return _dt(row[0]) if row and row[0] else None
    except Exception as e:
        log.warning(f"obs rollup: latest bucket query failed: {e}")
        return None


def rollup_lag_minutes(now: Optional[datetime] = None,
                       resolution: str = RES_MINUTE) -> Optional[float]:
    now = now or _now()
    latest = latest_bucket(resolution)
    if latest is None:
        return None
    return max(0.0, round((now - latest).total_seconds() / 60.0, 2))


def rollup_status(now: Optional[datetime] = None) -> Dict[str, Any]:
    available = rollup_available()
    return {
        "available": available,
        "lag_minutes": rollup_lag_minutes(now) if available else None,
    }



def _agg(values: Sequence[float]) -> Optional[Tuple[float, int]]:
    if not values:
        return None
    return (round(sum(values) / len(values), 3), len(values))


def _local_str(dt: datetime) -> str:
    return (dt.astimezone(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def fetch_usage_rows(start: datetime, end: datetime, resolution: str = "") -> List[tuple]:
    """取窗口内的 token 用量行（粗筛用本地时间字符串，±1 天放宽；精确分桶在 Python 侧做）。

    窗口由 `catch_up` 按缺口段给出（`_fetch_runs`），锁内只覆盖一段。

    读连接：未持进程锁时走 `read_cursor_for` 的线程本地只读连接（不进 db_lock）；
    单库/测试拓扑、`GRAPE_DOMAIN_LIB=0`、域无自有 DSN、DSN 库名 ≠ 主库名时由
    `read_cursor_for` 自身回落 `cursor_for`（仍持锁，行为与改造前一致）。
    """
    from src.kernel import db_registry
    lo = _local_str(start - timedelta(days=1))
    hi = _local_str(end + timedelta(days=1))
    sql = ("SELECT repo_key, created_at, input_tokens, output_tokens,"
           " cache_read_tokens, cache_write_tokens, reasoning_tokens"
           " FROM obs_llm_usage WHERE created_at >= ? AND created_at <= ?")
    t0 = time.monotonic()
    rows: List[tuple] = []
    try:
        if db_registry.db_lock_held():
            from src.kernel.owner_db import db_pair
            db, db_lock = db_pair("insight")
            with db_lock:
                c = db.cursor()
                c.execute(sql, (lo, hi))
                rows = list(c.fetchall())
        else:
            with db_registry.read_cursor_for("insight") as c:
                c.execute(sql, (lo, hi))
                rows = list(c.fetchall())
    except Exception as e:
        log.warning(f"obs rollup: usage fetch failed: {e}")
        return []
    finally:
        _record_fetch_metrics(resolution, time.monotonic() - t0, len(rows))
    return rows


def _record_fetch_metrics(resolution: str, seconds: float, rows: int) -> None:
    """上报单次取数时长/行数，超 `FETCH_SLOW_SECONDS` 打 WARN。

    指标只在 `observability` 可导入的进程存在（worker 包为 no-op 桩），失败不影响取数。
    """
    label = resolution or "unknown"
    try:
        from src.domains.insight.observability import (OBS_ROLLUP_USAGE_FETCH_ROWS,
                                                      OBS_ROLLUP_USAGE_FETCH_SECONDS)
        OBS_ROLLUP_USAGE_FETCH_SECONDS.labels(label).observe(seconds)
        OBS_ROLLUP_USAGE_FETCH_ROWS.labels(label).inc(rows)
    except Exception as e:
        log.debug(f"obs rollup: fetch metrics unavailable: {e}")
    if seconds >= FETCH_SLOW_SECONDS:
        log.warning(f"obs rollup: usage fetch slow: resolution={label} "
                    f"seconds={seconds:.2f} rows={rows}")


def _fetch_runs(resolution: str,
                buckets: Sequence[datetime]) -> List[Tuple[datetime, datetime, List[datetime]]]:
    """把待算桶按「相邻即同段」归并成取数窗口，返回 `[(窗口起, 窗口止, 桶列表)]`（新到旧）。

    窗口止 = 最新桶 + step，即只覆盖缺口本身。不按固定步长切块：`fetch_usage_rows`
    两端各放宽 1 天，切成 N 块后每块都要重扫放宽后的整段，行数按块数放大；缺口跨度
    已由 `max_minutes` / `max_hours` 限流。
    """
    step = timedelta(hours=1) if resolution == RES_HOUR else timedelta(minutes=1)
    ordered = sorted(set(buckets), reverse=True)
    runs: List[List[datetime]] = []
    cur: List[datetime] = []
    for b in ordered:
        if cur and cur[-1] - step != b:
            runs.append(cur)
            cur = []
        cur.append(b)
    if cur:
        runs.append(cur)
    return [(run[-1], run[0] + step, run) for run in runs]


def compute_bucket(start: datetime, end: datetime, usage_rows: Optional[List[tuple]] = None
                   ) -> Dict[str, Dict[str, Tuple[float, int]]]:
    per_repo: Dict[str, Dict[str, List[float]]] = {}

    def bucket(repo_key: str) -> Dict[str, List[float]]:
        return per_repo.setdefault(repo_key or "", {})

    s_iso, e_iso = _iso(start), _iso(end)

    from src.domains.runtime import public as runtime_public

    for repo_key, _status, n in runtime_public.task_status_counts_by_created_any(s_iso, e_iso):
        bucket(repo_key).setdefault("task_enqueued", []).append(float(n))

    for repo_key, status, n in runtime_public.task_status_counts_by_completed_any(s_iso, e_iso):
        st = (status or "").lower()
        m = bucket(repo_key)
        if st == "completed":
            m.setdefault("task_done", []).append(float(n))
        elif st == "failed":
            m.setdefault("task_failed", []).append(float(n))
        elif st == "cancelled":
            m.setdefault("task_cancelled", []).append(float(n))

    for repo_key, n in runtime_public.task_timeout_counts_by_repo_any(
            s_iso, e_iso, _TIMEOUT_FAIL_SIGNATURE):
        bucket(repo_key).setdefault("task_timeout", []).append(float(n))

    try:
        for repo_key, n in runtime_public.event_cascade_counts_by_repo_any(s_iso, e_iso):
            bucket(repo_key).setdefault("cascade_compensation", []).append(float(n))
    except Exception as e:
        log.warning(f"obs rollup: cascade compensation agg failed: {e}")

    for repo_key, created_at, started_at, completed_at in runtime_public.task_timing_rows_any(
            s_iso, e_iso):
        m = bucket(repo_key)
        cdt, sdt, edt = _dt(created_at), _dt(started_at), _dt(completed_at)
        if cdt and sdt and sdt >= cdt:
            m.setdefault("_queue_wait", []).append((sdt - cdt).total_seconds())
        if sdt and edt and edt >= sdt:
            m.setdefault("_duration", []).append((edt - sdt).total_seconds())

    if usage_rows is None:
        _res = RES_HOUR if end - start >= timedelta(hours=1) else RES_MINUTE
        usage_rows = fetch_usage_rows(start, end, _res)
    for repo_key, created_at, ti, to, tcr, tcw, tr in usage_rows:
        cdt = _dt(created_at)
        if not cdt or not (start <= cdt < end):
            continue
        m = bucket(repo_key)
        i_in = int(ti or 0)
        i_out = int(to or 0) + int(tr or 0)
        i_c = int(tcr or 0) + int(tcw or 0)
        m.setdefault("token_input", []).append(float(i_in))
        m.setdefault("token_output", []).append(float(i_out))
        m.setdefault("token_cache", []).append(float(i_c))
        m.setdefault("token_total", []).append(float(i_in + i_out + i_c))

    online = 0
    try:
        online = runtime_public.online_credential_count_any(_iso(end - timedelta(minutes=5)))
    except Exception as e:
        log.warning(f"obs rollup: online count failed: {e}")

    avail: Optional[Tuple[float, int]] = None
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        with db_lock:
            c = db.cursor()
            c.execute("SELECT SUM(online), COUNT(*) FROM obs_runtime_samples"
                      " WHERE sampled_at >= ? AND sampled_at < ?", (s_iso, e_iso))
            _row = c.fetchone()
            if _row and int(_row[1] or 0) > 0:
                avail = (float(_row[0] or 0), int(_row[1]))
    except Exception as e:
        log.warning(f"obs rollup: availability agg failed: {e}")

    out: Dict[str, Dict[str, Tuple[float, int]]] = {}
    for repo_key, m in per_repo.items():
        row: Dict[str, Tuple[float, int]] = {}
        if m.get("task_enqueued"):
            n = int(sum(m["task_enqueued"]))
            row["task_enqueued"] = (float(n), n)
        for k, metric in (("task_done", "task_done"), ("task_failed", "task_failed"),
                          ("task_cancelled", "task_cancelled"), ("task_timeout", "task_timeout"),
                          ("cascade_compensation", "cascade_compensation")):
            if m.get(k):
                n = int(sum(m[k]))
                row[metric] = (float(n), n)
        n_done = int(sum(m.get("task_done") or []))
        n_bad = int(sum(m.get("task_failed") or [])) + int(sum(m.get("task_cancelled") or []))
        if n_done + n_bad > 0:
            row["task_success_rate"] = (round(n_done * 100.0 / (n_done + n_bad), 2), n_done + n_bad)
        for metric, key in (("task_queue_wait_avg", "_queue_wait"), ("task_duration_avg", "_duration")):
            got = _agg(m.get(key) or [])
            if got:
                row[metric] = got
        for metric, key in (("task_queue_wait_p95", "_queue_wait"), ("task_duration_p95", "_duration")):
            vals = m.get(key) or []
            p = _p95(vals)
            if p is not None:
                row[metric] = (round(float(p), 3), len(vals))
        for metric in ("token_input", "token_output", "token_cache", "token_total"):
            if m.get(metric):
                vals = m[metric]
                row[metric] = (round(sum(vals), 3), len(vals))
        if row:
            out[_repo_dim(repo_key or "")] = row

    _unattr = out.pop(_repo_dim(""), None)
    _dims_for_global = list(out.values()) + ([_unattr] if _unattr else [])

    g: Dict[str, Tuple[float, int]] = {}
    for metric in SUM_METRICS:
        tot = sum(v for r in _dims_for_global if metric in r for v, _c in [r[metric]])
        cnt = sum(c for r in _dims_for_global if metric in r for _v, c in [r[metric]])
        if cnt:
            g[metric] = (round(tot, 3), cnt)
    tot_done = g.get("task_done", (0, 0))[0]
    tot_bad = g.get("task_failed", (0, 0))[0] + g.get("task_cancelled", (0, 0))[0]
    if tot_done + tot_bad > 0:
        g["task_success_rate"] = (round(tot_done * 100.0 / (tot_done + tot_bad), 2),
                                  int(tot_done + tot_bad))
    for metric in AVG_METRICS:
        num = sum(r[metric][0] * r[metric][1] for r in _dims_for_global if metric in r)
        den = sum(r[metric][1] for r in _dims_for_global if metric in r)
        if den:
            g[metric] = (round(num / den, 3), den)
    for metric in P95_METRICS:
        vals = [r[metric][0] for r in _dims_for_global if metric in r]
        cnts = [r[metric][1] for r in _dims_for_global if metric in r]
        if vals:
            g[metric] = (max(vals), sum(cnts))
    g["runtimes_online"] = (float(online), 1)
    if avail:
        g["engine_avail_online"] = (round(avail[0], 3), avail[1])
        g["engine_avail_total"] = (float(avail[1]), avail[1])
    out[DIM_GLOBAL] = g
    return out


def write_bucket(resolution: str, bucket_start: datetime, rows: Dict[str, Dict[str, Tuple[float, int]]]
                 ) -> int:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    b_iso = _iso(bucket_start)
    now_iso = _iso(_now())
    n = 0
    with db_lock:
        c = db.cursor()
        for dim_key, metrics in rows.items():
            repo_key = dim_key.split(":", 1)[1] if dim_key.startswith("repo:") else ""
            for metric, (value, cnt) in metrics.items():
                c.execute(
                    "INSERT INTO obs_metric_rollup (resolution, bucket_start, metric, dim_key,"
                    " repo_key, value, cnt, updated_at) VALUES (?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(resolution, bucket_start, metric, dim_key) DO UPDATE SET"
                    " value=excluded.value, cnt=excluded.cnt, repo_key=excluded.repo_key,"
                    " updated_at=excluded.updated_at",
                    (resolution, b_iso, metric, dim_key, repo_key, float(value), int(cnt), now_iso))
                n += 1
        db.commit()
    return n



def _existing_buckets(resolution: str, oldest: datetime, newest: datetime) -> set:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    out = set()
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT DISTINCT bucket_start FROM obs_metric_rollup"
                      " WHERE resolution=? AND bucket_start >= ? AND bucket_start <= ?",
                      (resolution, _iso(oldest), _iso(newest)))
            out = {r[0] for r in c.fetchall()}
    except Exception as e:
        log.warning(f"obs rollup: existing buckets failed: {e}")
    return out


def zero_activity_buckets(resolution: str, oldest: datetime, newest: datetime,
                          limit: int) -> List[datetime]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    ph = ",".join("?" * len(_ACTIVITY_METRICS))
    activity = f"SUM(CASE WHEN metric IN ({ph}) THEN ABS(value) ELSE 0 END)"
    out: List[datetime] = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SELECT bucket_start, {activity} AS activity FROM obs_metric_rollup"
                " WHERE resolution=? AND bucket_start >= ? AND bucket_start <= ?"
                " GROUP BY bucket_start"
                f" HAVING {activity} = 0"
                " ORDER BY bucket_start DESC LIMIT ?",
                (*_ACTIVITY_METRICS, resolution, _iso(oldest), _iso(newest),
                 *_ACTIVITY_METRICS, int(limit)))
            for r in c.fetchall():
                dt = _dt(r[0])
                if dt is not None:
                    out.append(dt)
    except Exception as e:
        log.warning(f"obs rollup: zero buckets query failed: {e}")
    return out


def missing_buckets(resolution: str, oldest: datetime, newest: datetime,
                    limit: int) -> List[datetime]:
    have = _existing_buckets(resolution, oldest, newest)
    step = timedelta(hours=1) if resolution == RES_HOUR else timedelta(minutes=1)
    out: List[datetime] = []
    cur = floor_bucket(newest, resolution)
    floor_oldest = floor_bucket(oldest, resolution)
    while cur >= floor_oldest and len(out) < limit:
        if _iso(cur) not in have:
            out.append(cur)
        cur = cur - step
    return out


def catch_up(now: Optional[datetime] = None, minute_back_min: int = 24 * 60,
             hour_back_hours: int = 30 * 24, max_minutes: int = 180,
             max_hours: int = 48, max_recompute_minutes: int = RECENT_RECOMPUTE_MINUTES,
             max_recompute_hours: int = RECENT_RECOMPUTE_HOURS, lock_lost=None) -> Dict[str, Any]:
    from src.domains.insight.observability.loop_leader import LeaseLostError

    def _check_lease() -> None:
        if lock_lost is not None and lock_lost():
            log.warning("obs metric rollup aborted: leader lease lost")
            raise LeaseLostError("obs metric rollup lost leader lease")

    now = now or _now()
    stats = {"minute_done": 0, "minute_recomputed": 0, "hour_done": 0,
             "hour_recomputed": 0, "rows": 0, "lag_minutes": None}
    cur_minute = floor_bucket(now, RES_MINUTE)
    oldest_m = cur_minute - timedelta(minutes=minute_back_min)
    newest_m = cur_minute - timedelta(minutes=1)
    if newest_m >= oldest_m:
        missing = missing_buckets(RES_MINUTE, oldest_m, newest_m, max_minutes)
        _missing = set(missing)
        zero_oldest_m = max(oldest_m, newest_m - timedelta(
            minutes=max(1, max_recompute_minutes) + 5))
        zero_m = [b for b in zero_activity_buckets(RES_MINUTE, zero_oldest_m, newest_m,
                                                   max_recompute_minutes) if b not in _missing]
        for win_start, win_end, run in _fetch_runs(RES_MINUTE, list(missing) + zero_m):
            _check_lease()
            _usage = fetch_usage_rows(win_start, win_end, RES_MINUTE)
            failed = False
            for b in run:
                _check_lease()
                try:
                    rows = compute_bucket(b, b + timedelta(minutes=1), _usage)
                    _check_lease()
                    n = write_bucket(RES_MINUTE, b, rows)
                    if b in _missing:
                        stats["rows"] += n
                        stats["minute_done"] += 1
                    else:
                        stats["minute_recomputed"] += 1
                except LeaseLostError:
                    raise
                except Exception as e:
                    log.warning(f"obs rollup minute {b} failed: {e}")
                    failed = True
                    break
            if failed:
                break
    cur_hour = floor_bucket(now, RES_HOUR)
    oldest_h = cur_hour - timedelta(hours=hour_back_hours)
    newest_h = cur_hour - timedelta(hours=1)
    if newest_h >= oldest_h:
        missing_h = missing_buckets(RES_HOUR, oldest_h, newest_h, max_hours)
        _missing_h = set(missing_h)
        zero_oldest_h = max(oldest_h, newest_h - timedelta(
            hours=max(1, max_recompute_hours) + 2))
        zero_h = [b for b in zero_activity_buckets(RES_HOUR, zero_oldest_h, newest_h,
                                                   max_recompute_hours) if b not in _missing_h]
        for win_start, win_end, run in _fetch_runs(RES_HOUR, list(missing_h) + zero_h):
            _check_lease()
            _usage_h = fetch_usage_rows(win_start, win_end, RES_HOUR)
            failed = False
            for b in run:
                _check_lease()
                try:
                    rows = compute_bucket(b, b + timedelta(hours=1), _usage_h)
                    _check_lease()
                    n = write_bucket(RES_HOUR, b, rows)
                    if b in _missing_h:
                        stats["rows"] += n
                        stats["hour_done"] += 1
                    else:
                        stats["hour_recomputed"] += 1
                except LeaseLostError:
                    raise
                except Exception as e:
                    log.warning(f"obs rollup hour {b} failed: {e}")
                    failed = True
                    break
            if failed:
                break
    stats["lag_minutes"] = rollup_lag_minutes(now)
    if (stats["minute_done"] or stats["hour_done"] or stats["minute_recomputed"]
            or stats["hour_recomputed"]):
        log.info(f"obs rollup: {stats}")
    return stats


def cleanup(now: Optional[datetime] = None) -> Dict[str, int]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    now = now or _now()
    cut_m = _iso(now - timedelta(days=MINUTE_RETENTION_DAYS))
    cut_h = _iso(now - timedelta(days=HOUR_RETENTION_DAYS))
    out = {"minute": 0, "hour": 0}
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM obs_metric_rollup WHERE resolution=? AND bucket_start < ?",
                      (RES_MINUTE, cut_m))
            out["minute"] = int(c.rowcount or 0)
            c.execute("DELETE FROM obs_metric_rollup WHERE resolution=? AND bucket_start < ?",
                      (RES_HOUR, cut_h))
            out["hour"] = int(c.rowcount or 0)
            db.commit()
        if out["minute"] or out["hour"]:
            log.info(f"obs rollup cleanup: {out}")
    except Exception as e:
        log.warning(f"obs rollup cleanup failed: {e}")
    return out



def series(metrics: Iterable[str], dim_keys: Iterable[str], start: datetime, end: datetime,
           resolution: str = RES_MINUTE) -> Dict[str, List[Dict[str, Any]]]:
    dims = [d for d in dim_keys if d]
    mets = [m for m in metrics if m]
    out: Dict[str, List[Dict[str, Any]]] = {m: [] for m in mets}
    if not dims or not mets:
        return out
    from src.kernel.owner_db import OwnerDomainUnavailable, db_pair_strict
    try:
        db, db_lock = db_pair_strict("insight")
    except OwnerDomainUnavailable as e:
        log.error(f"obs rollup series: insight owner DB unavailable, refusing silence: {e}")
        return out
    ph_d = ",".join("?" * len(dims))
    ph_m = ",".join("?" * len(mets))
    rows: List[tuple] = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"SELECT metric, bucket_start, value, cnt FROM obs_metric_rollup"
                      f" WHERE resolution=? AND metric IN ({ph_m}) AND dim_key IN ({ph_d})"
                      f" AND bucket_start >= ? AND bucket_start <= ? ORDER BY bucket_start",
                      (resolution, *mets, *dims, _iso(start), _iso(end)))
            rows = list(c.fetchall())
    except Exception as e:
        log.warning(f"obs rollup series failed: {e}")
        return out
    agg = _aggregate_series_rows(rows)
    for metric in mets:
        out[metric] = agg.get(metric, [])
    return out


def _aggregate_series_rows(rows: Iterable[tuple]) -> Dict[str, List[Dict[str, Any]]]:
    agg: Dict[Tuple[str, str], List[Tuple[float, int]]] = {}
    for metric, b_start, value, cnt in rows:
        agg.setdefault((metric, b_start), []).append((float(value or 0), int(cnt or 0)))
    out: Dict[str, List[Dict[str, Any]]] = {}
    for (metric, b_start), items in sorted(agg.items(), key=lambda kv: kv[0][1]):
        if metric in P95_METRICS:
            v = max(x[0] for x in items)
            n = sum(x[1] for x in items)
        elif metric in RATE_METRICS or metric in AVG_METRICS or metric in GAUGE_METRICS:
            den = sum(x[1] for x in items)
            v = round(sum(x[0] * x[1] for x in items) / den, 3) if den else 0.0
            n = den
        else:
            v = round(sum(x[0] for x in items), 3)
            n = sum(x[1] for x in items)
        out.setdefault(metric, []).append({"bucket": b_start, "value": v, "cnt": n})
    return out


def series_multi(specs: List[Dict[str, Any]]) -> List[Dict[str, List[Dict[str, Any]]]]:
    results: List[Dict[str, List[Dict[str, Any]]]] = []
    norm: List[Dict[str, Any]] = []
    all_mets: List[str] = []
    all_dims: List[str] = []
    all_res: List[str] = []
    lo: Optional[str] = None
    hi: Optional[str] = None
    for spec in specs or []:
        dims = [d for d in (spec.get("dim_keys") or []) if d]
        mets = [m for m in (spec.get("metrics") or []) if m]
        res = spec.get("resolution") or RES_MINUTE
        start = spec.get("start")
        end = spec.get("end")
        norm.append({"dims": set(dims), "mets": set(mets), "resolution": res,
                     "start": _iso(start) if start else "", "end": _iso(end) if end else ""})
        for m in mets:
            if m not in all_mets:
                all_mets.append(m)
        for d in dims:
            if d not in all_dims:
                all_dims.append(d)
        if res not in all_res:
            all_res.append(res)
        if start:
            s_iso = _iso(start)
            lo = s_iso if lo is None or s_iso < lo else lo
        if end:
            e_iso = _iso(end)
            hi = e_iso if hi is None or e_iso > hi else hi
    if not norm:
        return []
    empty_result = lambda s: {m: [] for m in (s.get("metrics") or []) if m}
    if not all_mets or not all_dims:
        return [empty_result(s) for s in specs]
    from src.kernel.owner_db import OwnerDomainUnavailable, db_pair_strict
    try:
        db, db_lock = db_pair_strict("insight")
    except OwnerDomainUnavailable as e:
        log.error(f"obs rollup series_multi: insight owner DB unavailable, refusing silence: {e}")
        return [empty_result(s) for s in specs]
    ph_d = ",".join("?" * len(all_dims))
    ph_m = ",".join("?" * len(all_mets))
    ph_r = ",".join("?" * len(all_res))
    sql = (f"SELECT metric, bucket_start, value, cnt, dim_key, resolution FROM obs_metric_rollup"
           f" WHERE resolution IN ({ph_r}) AND metric IN ({ph_m}) AND dim_key IN ({ph_d})")
    args: List[Any] = [*all_res, *all_mets, *all_dims]
    if lo is not None:
        sql += " AND bucket_start >= ?"
        args.append(lo)
    if hi is not None:
        sql += " AND bucket_start <= ?"
        args.append(hi)
    sql += " ORDER BY bucket_start"
    rows: List[tuple] = []
    try:
        c = db.cursor()
        with db_lock:
            c.execute(sql, tuple(args))
        rows = list(c.fetchall())
    except Exception as e:
        log.warning(f"obs rollup series_multi failed: {e}")
        return [empty_result(s) for s in specs]
    for spec, info in zip(specs, norm):
        sel = [r[:4] for r in rows
               if r[0] in info["mets"] and r[4] in info["dims"]
               and r[5] == info["resolution"]
               and r[1] and info["start"] <= r[1] <= info["end"]]
        agg = _aggregate_series_rows(sel)
        out = {m: agg.get(m, []) for m in (spec.get("metrics") or []) if m}
        results.append(out)
    return results


def has_data(resolution: str, start: datetime, end: datetime) -> bool:
    return bool(_existing_buckets(resolution, start, end))


def overview_trends(dim_keys: List[str], start: datetime, bucket_seconds: int, nbuckets: int,
                    max_lag_minutes: float = ROLLUP_LAG_ALERT_MINUTES
                    ) -> Optional[Dict[str, Any]]:
    end = start + timedelta(seconds=bucket_seconds * nbuckets)
    res = RES_MINUTE if bucket_seconds < 3600 else RES_HOUR
    data = series(["task_done", "task_failed", "task_cancelled",
                   "token_input", "token_output", "token_cache"], dim_keys, start, end, res)
    if not any(data.get(k) for k in data):
        return None
    latest_ts: Optional[datetime] = None
    for items in data.values():
        for item in items or []:
            dt = _dt(item.get("bucket"))
            if dt is not None and (latest_ts is None or dt > latest_ts):
                latest_ts = dt
    if latest_ts is None or (end - latest_ts) > timedelta(minutes=max_lag_minutes):
        log.warning(f"obs overview: rollup stale (latest={latest_ts}, end={end}, "
                    f"max_lag={max_lag_minutes}min), fallback to live")
        return None
    idx = {start + timedelta(seconds=i * bucket_seconds): i for i in range(nbuckets)}
    completed = [0] * nbuckets
    failed = [0] * nbuckets
    cancelled = [0] * nbuckets
    t_in = [0.0] * nbuckets
    t_out = [0.0] * nbuckets
    t_cache = [0.0] * nbuckets

    def slot(b_start: str) -> Optional[int]:
        dt = _dt(b_start)
        if dt is None:
            return None
        flo = start + timedelta(seconds=int((dt - start).total_seconds() // bucket_seconds)
                               * bucket_seconds)
        return idx.get(flo)

    for item in data["task_done"]:
        i = slot(item["bucket"])
        if i is not None:
            completed[i] += int(item["value"])
    for item in data["task_failed"]:
        i = slot(item["bucket"])
        if i is not None:
            failed[i] += int(item["value"])
    for item in data["task_cancelled"]:
        i = slot(item["bucket"])
        if i is not None:
            cancelled[i] += int(item["value"])
    for key, arr in (("token_input", t_in), ("token_output", t_out), ("token_cache", t_cache)):
        for item in data[key]:
            i = slot(item["bucket"])
            if i is not None:
                arr[i] += float(item["value"])
    rate = []
    for i in range(nbuckets):
        tot = completed[i] + failed[i] + cancelled[i]
        rate.append(round(completed[i] * 100.0 / tot, 1) if tot else None)
    return {
        "task_outcome": {
            "buckets": [(start + timedelta(seconds=i * bucket_seconds)).isoformat()
                        for i in range(nbuckets)],
            "completed": completed, "failed": failed, "cancelled": cancelled, "rate": rate,
        },
        "token_trend": {
            "buckets": [(start + timedelta(seconds=i * bucket_seconds)).isoformat()
                        for i in range(nbuckets)],
            "input": [int(x) for x in t_in], "output": [int(x) for x in t_out],
            "cache": [int(x) for x in t_cache],
        },
    }