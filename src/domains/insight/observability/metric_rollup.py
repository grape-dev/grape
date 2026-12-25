"""业务指标分钟/小时聚合（P1-2）：`obs_metric_rollup` 的写入、查询与留存。

为什么需要它：总览趋势与突变检测都在**直查 `agent_tasks` / `obs_llm_usage`**，表一大就慢；
而 SLO（P2-1）的"分钟桶比例法"扣减必须有**可靠的分钟级底座**。

口径（与设计 §6.2 一致，两处偏离已注明）：

| 项 | 值 |
|---|---|
| 表 | `obs_metric_rollup(resolution, bucket_start, metric, dim_key, repo_key, value, cnt)` |
| 分辨率 | `minute`（保留 7 天）+ `hour`（保留 30 天）；**小时桶直接从原始表重算**（精确，p95 不靠分钟值拼） |
| 维度 | `repo:<repo_key>`（各仓库）+ `global`（平台汇总；**只在 L2 暴露**） |
| 指标 | 任务量/结果/成功率、排队等待与耗时的 avg+p95、四种 token、`runtimes_online`（仅 global）、`engine_avail_online/total`（仅 global，引擎可用率小时桶预聚合，Issue #437） |
| `value`/`cnt` | `value` = 该桶的聚合值（计数/比率/均值/p95/求和）；`cnt` = 参与样本数（比率类=分母，便于加权平均） |
| 写入 | 60s 循环做**追赶式补齐**（重启/停机后自动补），每 tick 限量，避免长事务 |
| 补数跨度 | 分钟默认回看 24h、小时回看 30 天（首次安装即有可用趋势） |

**偏离设计的两点**（记录原因）：
1. 设计把主机资源也塞进本表；实际上设备资源已有 `obs_runtime_samples`（60s/7 天，服务资源曲线）——
   两边都写会重复，故**本表只做业务维度**。
2. 时间戳格式不统一：`agent_tasks.*` 是 **ISO(UTC)**，而 `obs_llm_usage.created_at` 走 DDL 默认
   `datetime('now')` → **MySQL 本地时间(CST)**。所以 token 桶用**放宽窗口 + Python 精确分桶**
   （`normalize_event_time` 会把无时区串按 CST 解释），不依赖字符串比较。这是个真实存在的坑。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.kernel.time_utils import normalize_event_time
from src.kernel.config import log
from src.domains.insight.observability.overview import _p95   # 复用同一分位数实现，避免两套口径
# 超时失败签名走 owner 域 public（原 import runtime.engine.task_timeout 内部模块）
from src.domains.runtime import public as _rt_timeout
_TIMEOUT_FAIL_SIGNATURE = _rt_timeout.timeout_fail_signature()

RES_MINUTE = "minute"
RES_HOUR = "hour"

MINUTE_RETENTION_DAYS = 7
HOUR_RETENTION_DAYS = 30

#: 需要按"求和"聚合的指标；比率/均值类按 cnt 加权；p95 取最大值（保守近似）
#: engine_avail_online/total（Issue #437）：引擎可用率的小时桶预聚合（仅 global 维），
#: SLO 据此读小时桶，不再每轮全窗扫 obs_runtime_samples
SUM_METRICS = ("task_enqueued", "task_done", "task_failed", "task_cancelled",
               "token_input", "token_output", "token_cache", "token_total",
               "engine_avail_online", "engine_avail_total",
               # Issue #516 M3：超时失败（timed out after）按仓库聚合（趋势/仪表盘消费）
               "task_timeout",
               # Issue #1938：事件回报丢失补偿次数（cascade_compensation，按仓库聚合）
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

_INCIDENT_WINDOWS_TABLE = "grape_t_obs_incident_windows"
_LOCK_BUCKETS: Dict[Tuple[str, str, str], List[float]] = {}
_HTTP5XX_BUCKETS: Dict[Tuple[str, str], List[float]] = {}


def floor_ten_min(ts: datetime) -> datetime:
    ts = ts.astimezone(timezone.utc)
    return ts.replace(minute=(ts.minute // 10) * 10, second=0, microsecond=0)


def _pct(values: List[float], q: float) -> float:
    """分位数（与 overview._p95 同一「就近取序」口径，返回 0 而非 None）。"""
    if not values:
        return 0.0
    vs = sorted(values)
    idx = max(0, min(len(vs) - 1, int(round(q * (len(vs) - 1)))))
    return round(vs[idx], 3)


def record_lock_hold_sample(sample: Dict[str, Any]) -> None:
    """看门狗采样默认 sink：按 10min 桶累加（不落库，flush 由告警轮驱动）。"""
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
    """记录某个上游进程的 5xx 计数器总量到所在桶（min/max 差分）。

    每个进程只观测**自身** HTTP_REQUESTS_TOTAL，upstream 缺省取本进程服务标签；
    各进程在同一 10min 桶内各写一行，窗口桶因此带上游维度（不再恒为单一进程）。
    """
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
    """进程 HTTP 5xx 计数器当前总量（读 prometheus 私有结构，失败返回 None）。"""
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
    """把已闭合（早于当前桶）的窗口桶聚合值落库；写失败丢弃该桶样本不抛出。

    返回写入行数。只在告警求值轮里被调（IO 不在看门狗/持锁线程）。
    """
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
    """5xx 计数所在上游进程标签。

    优先 ``GRAPE_SERVICE_NAME``（三库部署按角色注入 mgmt/event/worker/insight，
    是网关上游的真实粒度）；未注入时回落 ``GRAPE_PROCESS_ROLE``（event 与 worker
    同属 runtime，粒度较粗但仍有别于 insight），再缺省 mgmt。
    """
    try:
        import os
        return ((os.environ.get("GRAPE_SERVICE_NAME")
                 or os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower() or "mgmt")
    except Exception:
        return "mgmt"


def sample_and_flush_http_5xx(now: Optional[datetime] = None) -> int:
    """采样本进程 5xx 计数器并落库已闭合窗口桶（每个服务进程的周期上报入口）。

    返回写入行数。worker/event 等不自带告警轮的进程靠它把自身 5xx 上报到
    insight 的事故窗口表，使窗口桶覆盖网关后端的多进程上游。
    """
    total = http_5xx_totals_now()
    if total is not None:
        observe_http_5xx_total(total, now=now)
    return flush_closed_windows(now=now)


def lock_hold_windows(start: datetime, end: datetime, owner: str = "",
                     service: str = "") -> List[Dict[str, Any]]:
    """锁持有窗口桶查询：`[{bucket, owner, service, cnt, p95, p99, over_cnt}]`。

    p95/p99 与看门狗日志同序列（同一批样本、同一分位数口径）。
    """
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
    """网关 5xx 窗口桶查询：`[{bucket, service, cnt}]`（cnt = 该桶 5xx 计数）。"""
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
    """清空进程内累加器（测试用；生产不调用）。"""
    _LOCK_BUCKETS.clear()
    _HTTP5XX_BUCKETS.clear()



#: 最近 N 个「任务/token 全 0」的分钟桶允许重算（Issue #4336：源抖动期间写死的 0
#: 若永不重算，会长期冻结趋势）。只重算零值桶，正常有数据的桶不受影响。
RECENT_RECOMPUTE_MINUTES = 5
RECENT_RECOMPUTE_HOURS = 1

#: 读侧末端桶滞后告警阈值（分钟）；`overview` 超过该值回退 live。
ROLLUP_LAG_ALERT_MINUTES = 10

#: 用于判定「零值桶」的业务指标：这些全为 0 才说明该桶可能被源抖动写死。
_ACTIVITY_METRICS = (
    "task_enqueued", "task_done", "task_failed", "task_cancelled", "task_timeout",
    "token_input", "token_output", "token_cache", "token_total",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _dt(raw: Any) -> Optional[datetime]:
    """解析存储层时间（ISO 或 MySQL 本地串都行）。"""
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


# ---------------------------------------------------------------- 读侧可用性 / 滞后

def rollup_available() -> bool:
    """本进程能否安全读到 insight 属主库的 rollup。

    Issue #4336：非 insight 进程缺 ``GRAPE_DSN_INSIGHT`` 时，旧实现静默回落进程库，
    把空的 ``obs_metric_rollup`` 当成真实序列。这里给出显式判定，供读路径降级。
    """
    try:
        from src.kernel.owner_db import owner_available
        return owner_available("insight")
    except Exception as e:  # noqa: BLE001 - 判定失败按不可用处理（显式降级）
        log.warning(f"obs rollup: availability check failed: {e}")
        return False


def latest_bucket(resolution: str = RES_MINUTE) -> Optional[datetime]:
    """rollup 中该分辨率的最新桶（末端桶）。不可用/无数据返回 None。"""
    try:
        from src.kernel.owner_db import db_pair_strict
        db, db_lock = db_pair_strict("insight")
    except Exception as e:  # noqa: BLE001
        log.error(f"obs rollup: latest bucket read unavailable: {e}")
        return None
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT MAX(bucket_start) FROM obs_metric_rollup WHERE resolution=?",
                      (resolution,))
            row = c.fetchone()
        return _dt(row[0]) if row and row[0] else None
    except Exception as e:  # noqa: BLE001
        log.warning(f"obs rollup: latest bucket query failed: {e}")
        return None


def rollup_lag_minutes(now: Optional[datetime] = None,
                       resolution: str = RES_MINUTE) -> Optional[float]:
    """读侧滞后（now - 末端桶），单位分钟；无数据/不可用返回 None。

    正常运行时末端分钟桶是「上一分钟」，滞后约 1~2 分钟；持续 >10 分钟即读侧停摆。
    """
    now = now or _now()
    latest = latest_bucket(resolution)
    if latest is None:
        return None
    return max(0.0, round((now - latest).total_seconds() / 60.0, 2))


def rollup_status(now: Optional[datetime] = None) -> Dict[str, Any]:
    """读侧状态（供路由/自监控直接下发）：available + lag_minutes。"""
    available = rollup_available()
    return {
        "available": available,
        "lag_minutes": rollup_lag_minutes(now) if available else None,
    }


# ---------------------------------------------------------------- 计算

def _agg(values: Sequence[float]) -> Optional[Tuple[float, int]]:
    if not values:
        return None
    return (round(sum(values) / len(values), 3), len(values))


def _local_str(dt: datetime) -> str:
    """把 UTC 时刻转成"DB 本地"字符串（MySQL `datetime('now')` 写出来的形态，CST=UTC+8）。

    `obs_llm_usage.created_at` 走 DDL 默认值，落库就是这种形态——比较时不能用 ISO 串。
    """
    return (dt.astimezone(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def fetch_usage_rows(start: datetime, end: datetime) -> List[tuple]:
    """取窗口内的 token 用量行（粗筛用本地时间字符串，±1 天放宽；精确分桶在 Python 侧做）。

    `catch_up` 一次取整段窗口的行，避免每个桶都查一次库（回填 24h 时是 1440 次 → 1 次）。
    """
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    lo = _local_str(start - timedelta(days=1))
    hi = _local_str(end + timedelta(days=1))
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT repo_key, created_at, input_tokens, output_tokens,"
                      " cache_read_tokens, cache_write_tokens, reasoning_tokens"
                      " FROM obs_llm_usage WHERE created_at >= ? AND created_at <= ?", (lo, hi))
            return list(c.fetchall())
    except Exception as e:
        log.warning(f"obs rollup: usage fetch failed: {e}")
        return []


def compute_bucket(start: datetime, end: datetime, usage_rows: Optional[List[tuple]] = None
                   ) -> Dict[str, Dict[str, Tuple[float, int]]]:
    """算一个桶（[start, end)）的全部指标，按维度分组。

    `usage_rows` 可传入预算好的 token 行（`catch_up` 会对整段窗口只查一次库）。
    返回 `{dim_key: {metric: (value, cnt)}}`；维度含各仓库 + `global`。
    """
    per_repo: Dict[str, Dict[str, List[float]]] = {}

    def bucket(repo_key: str) -> Dict[str, List[float]]:
        return per_repo.setdefault(repo_key or "", {})

    s_iso, e_iso = _iso(start), _iso(end)

    # 任务/事件/凭据三张表归 runtime 域，只经其 public 原语取数（本模块不留跨域 SQL）。
    # 原实现是「整段持 db_lock 直查进程库」：单库拓扑下能给同一桶一个一致快照，三库拓扑
    # 下则是 1146 被吞成空桶。现在每条原语各自取连接 —— 桶是**已结束**的时间片，事后不再
    # 重算，桶间/桶内轻微漂移不影响趋势口径，换掉一致快照是这次收口的已知取舍。
    from src.domains.runtime import public as runtime_public

    # ① 新建任务（按 created_at）
    for repo_key, _status, n in runtime_public.task_status_counts_by_created_any(s_iso, e_iso):
        bucket(repo_key).setdefault("task_enqueued", []).append(float(n))

    # ② 终态任务（按 completed_at）：done/failed/cancelled + 成功率
    for repo_key, status, n in runtime_public.task_status_counts_by_completed_any(s_iso, e_iso):
        st = (status or "").lower()
        m = bucket(repo_key)
        if st == "completed":
            m.setdefault("task_done", []).append(float(n))
        elif st == "failed":
            m.setdefault("task_failed", []).append(float(n))
        elif st == "cancelled":
            m.setdefault("task_cancelled", []).append(float(n))

    # ②b Issue #516 M3：超时失败（timed out after 签名，worker 侧超时 kill 上报，
    #     PR #722 起常量集中在 task_timeout.py）按仓库计数——与告警指标同口径，
    #     供趋势/仪表盘消费。LIKE 通配符由 owner 域拼装，这里只传签名。
    for repo_key, n in runtime_public.task_timeout_counts_by_repo_any(
            s_iso, e_iso, _TIMEOUT_FAIL_SIGNATURE):
        bucket(repo_key).setdefault("task_timeout", []).append(float(n))

    # ②c Issue #1938：事件回报丢失补偿次数（events.report_missing=1）按仓库计数。
    #     与告警指标 cascade_compensation 同口径（窗口内补偿过的关联事件数）。
    #     独立 try/except：老库未迁出该列时 owner 域返回空（列探测在 owner 侧做），
    #     查询本身故障也不影响既有桶。
    try:
        for repo_key, n in runtime_public.event_cascade_counts_by_repo_any(s_iso, e_iso):
            bucket(repo_key).setdefault("cascade_compensation", []).append(float(n))
    except Exception as e:
        log.warning(f"obs rollup: cascade compensation agg failed: {e}")

    # ③ 排队等待与执行耗时（started_at 落在桶内的任务）
    for repo_key, created_at, started_at, completed_at in runtime_public.task_timing_rows_any(
            s_iso, e_iso):
        m = bucket(repo_key)
        cdt, sdt, edt = _dt(created_at), _dt(started_at), _dt(completed_at)
        if cdt and sdt and sdt >= cdt:
            m.setdefault("_queue_wait", []).append((sdt - cdt).total_seconds())
        if sdt and edt and edt >= sdt:
            m.setdefault("_duration", []).append((edt - sdt).total_seconds())

    # ④ Token（格式混用：粗筛在 fetch_usage_rows 里，精确分桶在 Python）
    for repo_key, created_at, ti, to, tcr, tcw, tr in (usage_rows if usage_rows is not None
                                                       else fetch_usage_rows(start, end)):
        cdt = _dt(created_at)
        if not cdt or not (start <= cdt < end):
            continue
        m = bucket(repo_key)
        i_in = int(ti or 0)
        i_out = int(to or 0) + int(tr or 0)      # reasoning 并入 output（与总览口径一致）
        i_c = int(tcr or 0) + int(tcw or 0)
        m.setdefault("token_input", []).append(float(i_in))
        m.setdefault("token_output", []).append(float(i_out))
        m.setdefault("token_cache", []).append(float(i_c))
        m.setdefault("token_total", []).append(float(i_in + i_out + i_c))

    # ⑤ 引擎在线数（仅 global，桶末时刻快照）—— 凭据表归 runtime，走其原语
    online = 0
    try:
        online = runtime_public.online_credential_count_any(_iso(end - timedelta(minutes=5)))
    except Exception as e:
        log.warning(f"obs rollup: online count failed: {e}")

    # ⑥ 引擎可用率采样（Issue #437）：SLO 的 engine_availability 从这里读小时桶，
    #    不再每轮评估全窗扫描 obs_runtime_samples（仅 global 维，桶内 SUM(online)/COUNT(*)）
    #    obs_runtime_samples 归本域（insight），直查进程库不变。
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
                          # Issue #1938：回报丢失补偿次数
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

    # 未归属的用量（chat/im/wiki 等主控机内运行的引擎，没有 repo_key）：
    # **不进任何仓库维度**（否则会冒出一个 `repo:` 空维度），但**要计入 global**——
    # 否则全局 token 趋势永远看不到这部分真实开销。
    _unattr = out.pop(_repo_dim(""), None)
    _dims_for_global = list(out.values()) + ([_unattr] if _unattr else [])

    # ---- global：各指标按口径汇总 ----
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
    for metric in AVG_METRICS:      # 加权平均（按 cnt 权重）
        num = sum(r[metric][0] * r[metric][1] for r in _dims_for_global if metric in r)
        den = sum(r[metric][1] for r in _dims_for_global if metric in r)
        if den:
            g[metric] = (round(num / den, 3), den)
    for metric in P95_METRICS:      # 各仓库 p95 取最大（保守，宁高不低）
        vals = [r[metric][0] for r in _dims_for_global if metric in r]
        cnts = [r[metric][1] for r in _dims_for_global if metric in r]
        if vals:
            g[metric] = (max(vals), sum(cnts))
    g["runtimes_online"] = (float(online), 1)
    if avail:      # 引擎可用率预聚合（仅 global；见 ⑥）
        g["engine_avail_online"] = (round(avail[0], 3), avail[1])
        g["engine_avail_total"] = (float(avail[1]), avail[1])
    out[DIM_GLOBAL] = g
    return out


def write_bucket(resolution: str, bucket_start: datetime, rows: Dict[str, Dict[str, Tuple[float, int]]]
                 ) -> int:
    """写入/更新一个桶（幂等：同一 (resolution, bucket, metric, dim) 覆盖）。返回写入行数。"""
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


# ---------------------------------------------------------------- 追赶补齐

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
    """最近窗口内「业务指标全 0」的桶（从新到旧，最多 limit 个）。

    Issue #4336：桶一旦写入就不再进入 `missing_buckets`，若写入时源表短暂抖动
    （连接/事务失败被吞成空桶），该 0 会永久冻结。这里只挑业务指标全 0 的桶，
    由 `catch_up` 用当前源数据重算；正常有数据的桶不会重复计算。
    """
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
    """取尚未聚合的桶（最多 limit 个）。

    **从新到旧**：重启/停机后的回填优先补最近的桶 —— 用户/图表看的是当下的趋势，
    历史缺口在后续 tick 里慢慢补齐；反过来（从旧到新）会让"当前趋势"缺数据好几分钟。
    """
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
             max_recompute_hours: int = RECENT_RECOMPUTE_HOURS) -> Dict[str, Any]:
    """追赶式补齐：把缺的分钟/小时桶算出来。

    - 分钟：回看 `minute_back_min`（默认 24h），每 tick 最多 `max_minutes` 个（限流，避免长事务）
    - 小时：回看 `hour_back_hours`（默认 30 天），每 tick 最多 `max_hours` 个
    - 只算**已结束**的桶（当前这一分钟/小时还在变，不写）
    - Issue #4336：最近 `max_recompute_minutes` 个业务指标全 0 的桶每 tick 重算，
      让源恢复后的真实数据能覆盖写死的 0（`minute_recomputed` 单独计数，不改变
      `minute_done` 的既有语义）。
    """
    now = now or _now()
    stats = {"minute_done": 0, "minute_recomputed": 0, "hour_done": 0,
             "hour_recomputed": 0, "rows": 0, "lag_minutes": None}
    # 分钟桶
    cur_minute = floor_bucket(now, RES_MINUTE)
    oldest_m = cur_minute - timedelta(minutes=minute_back_min)
    newest_m = cur_minute - timedelta(minutes=1)
    if newest_m >= oldest_m:
        _usage = fetch_usage_rows(oldest_m, newest_m + timedelta(minutes=1))
        missing = missing_buckets(RES_MINUTE, oldest_m, newest_m, max_minutes)
        for b in missing:
            try:
                rows = compute_bucket(b, b + timedelta(minutes=1), _usage)
                stats["rows"] += write_bucket(RES_MINUTE, b, rows)
                stats["minute_done"] += 1
            except Exception as e:
                log.warning(f"obs rollup minute {b} failed: {e}")
                break
        # 零值桶重算（已存在、但最近业务指标全 0）；只扫最近一小段，避免全窗口聚合
        _missing = set(missing)
        zero_oldest_m = max(oldest_m, newest_m - timedelta(
            minutes=max(1, max_recompute_minutes) + 5))
        for b in zero_activity_buckets(RES_MINUTE, zero_oldest_m, newest_m,
                                       max_recompute_minutes):
            if b in _missing:
                continue
            try:
                rows = compute_bucket(b, b + timedelta(minutes=1), _usage)
                write_bucket(RES_MINUTE, b, rows)
                stats["minute_recomputed"] += 1
            except Exception as e:
                log.warning(f"obs rollup minute {b} recompute failed: {e}")
                break
    # 小时桶
    cur_hour = floor_bucket(now, RES_HOUR)
    oldest_h = cur_hour - timedelta(hours=hour_back_hours)
    newest_h = cur_hour - timedelta(hours=1)
    if newest_h >= oldest_h:
        _usage_h = fetch_usage_rows(oldest_h, newest_h + timedelta(hours=1))
        missing_h = missing_buckets(RES_HOUR, oldest_h, newest_h, max_hours)
        for b in missing_h:
            try:
                rows = compute_bucket(b, b + timedelta(hours=1), _usage_h)
                stats["rows"] += write_bucket(RES_HOUR, b, rows)
                stats["hour_done"] += 1
            except Exception as e:
                log.warning(f"obs rollup hour {b} failed: {e}")
                break
        _missing_h = set(missing_h)
        zero_oldest_h = max(oldest_h, newest_h - timedelta(
            hours=max(1, max_recompute_hours) + 2))
        for b in zero_activity_buckets(RES_HOUR, zero_oldest_h, newest_h,
                                       max_recompute_hours):
            if b in _missing_h:
                continue
            try:
                rows = compute_bucket(b, b + timedelta(hours=1), _usage_h)
                write_bucket(RES_HOUR, b, rows)
                stats["hour_recomputed"] += 1
            except Exception as e:
                log.warning(f"obs rollup hour {b} recompute failed: {e}")
                break
    stats["lag_minutes"] = rollup_lag_minutes(now)
    if (stats["minute_done"] or stats["hour_done"] or stats["minute_recomputed"]
            or stats["hour_recomputed"]):
        log.info(f"obs rollup: {stats}")
    return stats


def cleanup(now: Optional[datetime] = None) -> Dict[str, int]:
    """留存清理：分钟 7 天、小时 30 天。"""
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


# ---------------------------------------------------------------- 查询

def series(metrics: Iterable[str], dim_keys: Iterable[str], start: datetime, end: datetime,
           resolution: str = RES_MINUTE) -> Dict[str, List[Dict[str, Any]]]:
    """按桶取序列：`{metric: [{bucket, value, cnt}]}`。

    - 求和类：同桶多维度相加；比率/均值类：按 `cnt` 加权合并；p95 类：取最大（保守）
    - 维度为空 → 返回空序列（**绝不降级成全量**）
    """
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
    """总览趋势（任务量与结果 / Token）：从 rollup 读并聚到目标桶宽；无数据返回 None（调用方回退直查）。

    返回与 `overview.build_overview` 的 charts 同形状（buckets/completed/failed/cancelled/rate）。

    Issue #4336：末端桶滞后超过 ``max_lag_minutes``（或读侧不可用）时返回 None，
    让总览回退 live，避免把「读侧停摆」渲染成整段全 0。
    """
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