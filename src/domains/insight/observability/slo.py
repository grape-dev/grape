
from __future__ import annotations

import json

import os

from datetime import datetime, timedelta, timezone

from typing import Any, Dict, List, Optional, Tuple

from src.kernel.config import log

SLI_SUCCESS = "task_success_rate"

SLI_LATENCY = "task_queue_wait_p95"

SLI_AVAIL = "engine_availability"

SLI_TYPES = (SLI_SUCCESS, SLI_LATENCY, SLI_AVAIL)

DEFAULTS: List[Dict[str, Any]] = [
    {"name": SLI_SUCCESS, "sli_type": SLI_SUCCESS, "scope_type": "global",
     "target": 0.99, "window_days": 30, "threshold_json": "{}"},
    {"name": SLI_LATENCY, "sli_type": SLI_LATENCY, "scope_type": "global",
     "target": 0.95, "window_days": 30, "threshold_json": '{"max_p95_sec": 300}'},
    {"name": SLI_AVAIL, "sli_type": SLI_AVAIL, "scope_type": "engine",
     "target": 0.99, "window_days": 30, "threshold_json": "{}"},
]

STATE_OK = "ok"

STATE_WARNING = "warning"

STATE_BREACHED = "breached"

STATE_NO_DATA = "no_data"

WARN_CONSUMED = 0.75

_EPS = 1e-9

MAX_WINDOW_DAYS = 30

MAX_BURN_POINTS = 240

_RES_HOUR = "hour"

EVAL_INTERVAL_META_KEY = "slo_eval_interval_sec"

EVAL_INTERVAL_ENV = "SLO_EVAL_INTERVAL_SEC"

DEFAULT_EVAL_INTERVAL_SEC = 300

MIN_EVAL_INTERVAL_SEC = 60

def eval_interval_sec() -> int:
    raw = ""
    try:
        from src.domains.mgmt.public import get_meta_value
        raw = str(get_meta_value(EVAL_INTERVAL_META_KEY) or "").strip()
    except Exception:
        raw = ""
    if not raw:
        raw = str(os.environ.get(EVAL_INTERVAL_ENV) or "").strip()
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_EVAL_INTERVAL_SEC
    return max(MIN_EVAL_INTERVAL_SEC, v)

def _now() -> datetime:
    return datetime.now(timezone.utc)

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()

def _dt(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip().replace("Z", "+00:00")
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

def _json(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(str(raw or "{}"))
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}

def seed_defaults() -> int:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    added = 0
    try:
        with db_lock:
            c = db.cursor()
            for d in DEFAULTS:
                c.execute("SELECT id FROM obs_slo WHERE name=?", (d["name"],))
                if c.fetchone():
                    continue
                c.execute("INSERT INTO obs_slo (name, sli_type, scope_type, scope_key, target,"
                          " window_days, threshold_json, enabled, created_by)"
                          " VALUES (?,?,?,?,?,?,?,1,'seed')",
                          (d["name"], d["sli_type"], d["scope_type"], "", float(d["target"]),
                           int(d["window_days"]), d["threshold_json"]))
                added += 1
            db.commit()
    except Exception as e:
        log.warning(f"slo seed failed: {e}")
    return added

def _row_to_slo(row: tuple, cols: List[str]) -> Dict[str, Any]:
    d = dict(zip(cols, row))
    d["target"] = float(d.get("target") or 0)
    d["window_days"] = int(d.get("window_days") or 30)
    d["enabled"] = bool(d.get("enabled"))
    d["threshold"] = _json(d.get("threshold_json"))
    return d

_SLO_COLS = ("id", "name", "sli_type", "scope_type", "scope_key", "target", "window_days",
             "threshold_json", "enabled", "created_by", "created_at", "updated_at")

def list_slos(enabled_only: bool = True) -> List[Dict[str, Any]]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    sql = f"SELECT {','.join(_SLO_COLS)} FROM obs_slo"
    if enabled_only:
        sql += " WHERE enabled=1"
    sql += " ORDER BY id"
    out: List[Dict[str, Any]] = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(sql)
            rows = c.fetchall()
        out = [_row_to_slo(r, list(_SLO_COLS)) for r in rows]
    except Exception as e:
        log.warning(f"slo list failed: {e}")
    return out

def get_slo(slo_id: int) -> Optional[Dict[str, Any]]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"SELECT {','.join(_SLO_COLS)} FROM obs_slo WHERE id=?", (int(slo_id),))
            row = c.fetchone()
        return _row_to_slo(tuple(row), list(_SLO_COLS)) if row else None
    except Exception as e:
        log.warning(f"slo get failed: {e}")
        return None

def create_slo(name: str, sli_type: str, scope_type: str = "global", scope_key: str = "",
               target: float = 0.99, window_days: int = 30,
               threshold_json: str = "{}", created_by: str = "") -> int:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    if sli_type not in SLI_TYPES:
        raise ValueError(f"unknown sli_type: {sli_type}")
    if scope_type not in ("repo", "global", "engine"):
        raise ValueError(f"unknown scope_type: {scope_type}")
    name = str(name or "").strip()[:64]
    if not name:
        raise ValueError("name required")
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM obs_slo WHERE name=?", (name,))
        row = c.fetchone()
        if row:
            return int(row[0])
        c.execute("INSERT INTO obs_slo (name, sli_type, scope_type, scope_key, target,"
                  " window_days, threshold_json, enabled, created_by)"
                  " VALUES (?,?,?,?,?,?,?,1,?)",
                  (name, sli_type, scope_type, str(scope_key or ""),
                   float(target), int(window_days), str(threshold_json or "{}"),
                   str(created_by or "")))
        db.commit()
        return int(c.lastrowid or 0)

_UPDATABLE = ("target", "window_days", "threshold_json", "enabled", "scope_type", "scope_key")

def update_slo(slo_id: int, **fields: Any) -> bool:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    sets, params = [], []
    for k, v in fields.items():
        if k not in _UPDATABLE or v is None:
            continue
        if k == "enabled":
            v = 1 if v else 0
        elif k in ("target",):
            v = float(v)
            if not (0 < v < 1):
                raise ValueError("target 必须在 (0,1) 之间")
        elif k == "window_days":
            v = max(1, min(int(v), MAX_WINDOW_DAYS))
        sets.append(f"{k}=?")
        params.append(v)
    if not sets:
        return False
    params.append(int(slo_id))
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"UPDATE obs_slo SET {','.join(sets)}, updated_at=datetime('now') WHERE id=?",
                      tuple(params))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"slo update failed: {e}")
        return False

def _hour_buckets(start: datetime, end: datetime) -> List[datetime]:
    out: List[datetime] = []
    cur = start.replace(minute=0, second=0, microsecond=0)
    if cur < start:
        cur = start.replace(minute=0, second=0, microsecond=0)
    while cur < end:
        out.append(cur)
        cur = cur + timedelta(hours=1)
    return out

def _rollup_hour_series(metrics: List[str], dim_keys: List[str],
                        start: datetime, end: datetime) -> Dict[str, List[Dict[str, Any]]]:
    from src.domains.insight.observability import metric_rollup
    return metric_rollup.series(metrics, dim_keys, start, end, _RES_HOUR)

def _success_buckets(dim_keys: List[str], start: datetime, end: datetime,
                     data: Optional[Dict[str, List[Dict[str, Any]]]] = None
                     ) -> List[Tuple[str, float, float]]:
    data = _rollup_hour_series(["task_done", "task_failed", "task_cancelled"],
                               dim_keys, start, end)
    idx: Dict[str, Dict[str, float]] = {}
    for metric in ("task_done", "task_failed", "task_cancelled"):
        for pt in (data.get(metric) or []):
            b = str(pt.get("bucket") or "")
            if not b:
                continue
            slot = idx.setdefault(b, {"good": 0.0, "bad": 0.0})
            slot["good" if metric == "task_done" else "bad"] += float(pt.get("value") or 0)
    return [(b, v["good"], v["good"] + v["bad"]) for b, v in sorted(idx.items())]

def _latency_buckets(dim_keys: List[str], start: datetime, end: datetime, max_p95_sec: float,
                     data: Optional[Dict[str, List[Dict[str, Any]]]] = None
                     ) -> Tuple[List[Tuple[str, float, float]], Optional[float]]:
    data = _rollup_hour_series(["task_queue_wait_p95"], dim_keys, start, end)
    pts = [p for p in (data.get("task_queue_wait_p95") or []) if p.get("cnt")]
    if not pts:
        return [], None
    rows: List[Tuple[str, float, float]] = []
    vals: List[float] = []
    for p in pts:
        v = float(p.get("value") or 0)
        vals.append(v)
        rows.append((str(p.get("bucket") or ""), 1.0 if v <= max_p95_sec else 0.0, 1.0))
    vals.sort()
    k = max(0, min(len(vals) - 1, int(round(0.95 * (len(vals) - 1)))))
    return rows, round(vals[k], 3)

def _availability_raw_buckets(start: datetime, end: datetime
                              ) -> List[Tuple[str, float, float]]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    if start >= end:
        return []
    s_iso, e_iso = _iso(start), _iso(end)
    rows: List[tuple] = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT substr(sampled_at, 1, 13) AS h, SUM(online), COUNT(*)"
                      " FROM obs_runtime_samples WHERE sampled_at >= ? AND sampled_at < ?"
                      " GROUP BY h ORDER BY h", (s_iso, e_iso))
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"slo availability query failed: {e}")
        return []
    out: List[Tuple[str, float, float]] = []
    for h, good, total in rows:
        b = f"{h}:00:00+00:00"
        out.append((b, float(good or 0), float(total or 0)))
    return out

def _availability_buckets(start: datetime, end: datetime,
                          not_before: Optional[datetime] = None
                          ) -> Tuple[List[Tuple[str, float, float]], int]:
    if not_before and not_before > start:
        start = not_before
    if start >= end:
        return [], 0
    cur_hour = end.replace(minute=0, second=0, microsecond=0)
    closed_end = min(end, cur_hour)
    out: List[Tuple[str, float, float]] = []
    pending_hours = 0
    if closed_end > start:
        h1 = start.replace(minute=0, second=0, microsecond=0)
        if h1 < start:
            h1 += timedelta(hours=1)
        rollup_rows: List[Tuple[str, float, float]] = []
        if closed_end > h1:
            try:
                from src.domains.insight.observability import metric_rollup
                data = metric_rollup.series(["engine_avail_online", "engine_avail_total"],
                                            ["global"], h1, closed_end, _RES_HOUR)
                on = {str(p.get("bucket") or ""): float(p.get("value") or 0)
                      for p in (data.get("engine_avail_online") or [])}
                tot = {str(p.get("bucket") or ""): float(p.get("value") or 0)
                       for p in (data.get("engine_avail_total") or [])}
                for b in sorted(set(on) | set(tot)):
                    t = tot.get(b, 0.0)
                    if t > 0:
                        rollup_rows.append((b, on.get(b, 0.0), t))
            except Exception as e:
                log.warning(f"slo availability rollup read failed: {e}")
        covered = _engine_avail_covered_hours(h1, closed_end)
        if covered:
            out.extend(rollup_rows)
            if h1 > start:
                out.extend(_availability_raw_buckets(start, h1))
            missing = [h for h in _iter_closed_hours(h1, closed_end)
                       if _iso(h) not in covered]
            if missing:
                pending_hours = len(missing)
                try:
                    from src.domains.insight.observability import slo_backfill
                    slo_backfill.schedule(missing[0], missing[-1] + timedelta(hours=1))
                    log.info(f"slo availability: {len(missing)} closed hour(s) missing from"
                             f" rollup, background backfill scheduled (Issue #544 L1)")
                except Exception as e:
                    log.warning(f"slo availability: schedule backfill failed: {e}")
            out.sort(key=lambda r: r[0])
        else:
            pending_hours = max(0, int((closed_end - h1).total_seconds() // 3600))
            try:
                from src.domains.insight.observability import slo_backfill
                slo_backfill.schedule(h1, closed_end)
                log.warning("slo availability: no engine_avail_* rollup rows yet,"
                            " background backfill scheduled (Issue #544 L1)")
            except Exception as e:
                log.warning(f"slo availability: schedule backfill failed: {e}")
    if end > cur_hour:
        out.extend(_availability_raw_buckets(max(start, cur_hour), end))
    return out, pending_hours

def _iter_closed_hours(h1: datetime, closed_end: datetime) -> List[datetime]:
    h = h1
    out: List[datetime] = []
    while h < closed_end:
        out.append(h)
        h += timedelta(hours=1)
    return out

def _engine_avail_covered_hours(h1: datetime, closed_end: datetime) -> set:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    out: set = set()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT DISTINCT bucket_start FROM obs_metric_rollup"
                " WHERE resolution='hour' AND metric='engine_avail_total' AND dim_key='global'"
                " AND bucket_start >= ? AND bucket_start < ?",
                (_iso(h1), _iso(closed_end)))
            out = {r[0] for r in c.fetchall()}
    except Exception as e:
        log.warning(f"slo availability covered query failed: {e}")
    return out

def window_of(slo: Dict[str, Any], now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    days = max(1, min(int(slo.get("window_days") or 30), MAX_WINDOW_DAYS))
    end = now or _now()
    return end - timedelta(days=days), end

def compute(slo: Dict[str, Any], dim_keys: List[str], now: Optional[datetime] = None,
            allow_engine: bool = False, with_burn: bool = True,
            rollup_data: Optional[Dict[str, List[Dict[str, Any]]]] = None) -> Dict[str, Any]:
    start, end = window_of(slo, now)
    sli = slo.get("sli_type") or ""
    target = float(slo.get("target") or 0)
    thr = slo.get("threshold") or {}
    buckets: List[Tuple[str, float, float]] = []
    value: Optional[float] = None
    extra: Dict[str, Any] = {}
    reason = ""
    if sli == SLI_SUCCESS:
        buckets = _success_buckets(dim_keys, start, end, data=rollup_data)
    elif sli == SLI_LATENCY:
        max_p95 = float(thr.get("max_p95_sec") or 300)
        buckets, wp95 = _latency_buckets(dim_keys, start, end, max_p95, data=rollup_data)
        extra["max_p95_sec"] = max_p95
        extra["window_p95_sec"] = wp95
    elif sli == SLI_AVAIL:
        if not allow_engine:
            reason = "l2_only"
        else:
            nb = _dt(slo.get("created_at"))
            buckets, _avail_pending = _availability_buckets(start, end, not_before=nb)
            if _avail_pending:
                extra["avail_backfill_pending_hours"] = _avail_pending
    else:
        reason = "unknown_sli"

    data_buckets = [(b, g, t) for (b, g, t) in buckets if t > 0]
    total = sum(_t for _b, _g, _t in data_buckets)
    good = sum(_g for _b, _g, _t in data_buckets)
    budget_total = (1.0 - target) * len(data_buckets)
    bad_buckets = [b for (b, g, t) in data_buckets if (g / t) < target]
    consumed = float(len(bad_buckets))
    consumed_ratio = (consumed / budget_total) if budget_total > 0 else 0.0
    if reason:
        state = STATE_NO_DATA
    elif not data_buckets:
        state = STATE_NO_DATA
        reason = "no_buckets"
    elif consumed_ratio >= 1.0 - _EPS:
        state = STATE_BREACHED
    elif consumed_ratio >= WARN_CONSUMED - _EPS:
        state = STATE_WARNING
    else:
        state = STATE_OK
    value = (good / total) if total > 0 else None
    out: Dict[str, Any] = {
        "slo_id": slo.get("id"), "name": slo.get("name"), "sli_type": sli,
        "scope_type": slo.get("scope_type") or "global",
        "scope_key": slo.get("scope_key") or "",
        "target": target, "window_days": int(slo.get("window_days") or 30),
        "window_start": _iso(start), "window_end": _iso(end),
        "value": (round(value, 6) if value is not None else None),
        "good": round(good, 3), "total": round(total, 3),
        "buckets": len(data_buckets),
        "budget_total": round(budget_total, 3),
        "budget_consumed": round(consumed, 3),
        "budget_remaining_pct": (round(max(0.0, 1.0 - consumed_ratio) * 100, 2)
                                 if budget_total > 0 else None),
        "bad_buckets": len(bad_buckets),
        "state": state, "reason": reason,
        "dim_keys": list(dim_keys),
    }
    out.update(extra)
    if with_burn:
        out["burn"] = burn_series(data_buckets, target, start, end)
    return out

def burn_series(data_buckets: List[Tuple[str, float, float]], target: float,
                start: datetime, end: datetime) -> List[Dict[str, Any]]:
    pts: List[Dict[str, Any]] = []
    cum = 0.0
    budget_total = (1.0 - target) * len(data_buckets)
    for i, (b, g, t) in enumerate(data_buckets):
        if (g / t) < target:
            cum += 1.0
        used_pct = (cum / budget_total * 100.0) if budget_total > 0 else 0.0
        pts.append({"bucket": b, "ideal_pct": round((i + 1) / max(1, len(data_buckets)) * 100.0, 2),
                    "used_pct": round(used_pct, 2), "bad": 1 if (g / t) < target else 0})
    if len(pts) > MAX_BURN_POINTS:
        step = len(pts) // MAX_BURN_POINTS + 1
        thinned = pts[::step]
        if thinned[-1] is not pts[-1]:
            thinned.append(pts[-1])
        pts = thinned
    return pts

def summary_for(slo: Dict[str, Any], dim_keys: List[str], now: Optional[datetime] = None,
                allow_engine: bool = False) -> Dict[str, Any]:
    full = compute(slo, dim_keys, now=now, allow_engine=allow_engine, with_burn=False)
    return {k: v for k, v in full.items() if k != "burn"}

def write_snapshot(summary: Dict[str, Any], bucket_start: Optional[datetime] = None) -> bool:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO obs_slo_snapshots (slo_id, bucket_start, window_start, window_end,"
                      " good, total, value, budget_total, budget_consumed, state)"
                      " VALUES (?,?,?,?,?,?,?,?,?,?)"
                      " ON CONFLICT(slo_id, bucket_start) DO UPDATE SET"
                      " window_start=excluded.window_start, window_end=excluded.window_end,"
                      " good=excluded.good, total=excluded.total, value=excluded.value,"
                      " budget_total=excluded.budget_total, budget_consumed=excluded.budget_consumed,"
                      " state=excluded.state, computed_at=datetime('now')",
                      (int(summary.get("slo_id") or 0), _iso(bucket_start or _now()),
                       str(summary.get("window_start") or ""), str(summary.get("window_end") or ""),
                       float(summary.get("good") or 0), float(summary.get("total") or 0),
                       float(summary.get("value") or 0), float(summary.get("budget_total") or 0),
                       float(summary.get("budget_consumed") or 0), str(summary.get("state") or "ok")))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"slo snapshot write failed: {e}")
        return False

def snapshots(slo_id: int, limit: int = 168) -> List[Dict[str, Any]]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    out: List[Dict[str, Any]] = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT bucket_start, window_start, window_end, good, total, value,"
                      " budget_total, budget_consumed, state, computed_at"
                      " FROM obs_slo_snapshots WHERE slo_id=? ORDER BY bucket_start DESC LIMIT ?",
                      (int(slo_id), max(1, min(int(limit), 1000))))
            rows = c.fetchall()
        cols = ["bucket_start", "window_start", "window_end", "good", "total", "value",
                "budget_total", "budget_consumed", "state", "computed_at"]
        out = [dict(zip(cols, r)) for r in reversed(rows)]
    except Exception as e:
        log.warning(f"slo snapshots failed: {e}")
    return out

SLO_RULE_ID = 0

SLO_RULE_NAME = "slo_breached"

def repo_dims(repo: str, user: Optional[Dict[str, Any]] = None,
              check_visible: bool = True) -> List[str]:
    from src.kernel.repo_key import to_repo_key
    sk = str(repo or "").strip()
    if not sk:
        return []
    want = set(repo_key_candidates(to_repo_key(sk)))
    if check_visible:
        from src.domains.insight.observability.overview import RepoNotVisible, visible_repo_keys
        hit = sorted(want & set(visible_repo_keys(user or {})))
        if not hit:
            raise RepoNotVisible(sk)
        return [f"repo:{hit[0]}"]
    key = sorted(want)[0]
    return [f"repo:{key}"]


def _scope_context(user: Optional[Dict[str, Any]], global_scope: bool,
                   repo: str) -> Tuple[set, List[str], Optional[List[str]]]:
    if repo:
        if global_scope:
            return set(), [], repo_dims(repo, check_visible=False)
        visible = _visible_set(user)
        return visible, [], repo_dims(repo, check_visible=True, visible=visible)
    if global_scope:
        return set(), ["global"], None
    visible = _visible_set(user)
    return visible, [f"repo:{k}" for k in sorted(visible)], None


def scope_dims(slo: Dict[str, Any], user: Optional[Dict[str, Any]] = None,
               global_scope: bool = False, repo: str = "") -> List[str]:
    if repo:
        return repo_dims(repo, user=user, check_visible=not global_scope)
    if global_scope:
        return ["global"]
    if (slo.get("scope_type") or "global") == "repo" and slo.get("scope_key"):
        return [f"repo:{slo['scope_key']}"]
    try:
        from src.domains.insight.observability.overview import visible_repo_keys
        return [f"repo:{k}" for k in sorted(visible_repo_keys(user or {}))]
    except Exception as e:
        log.warning(f"slo scope dims failed: {e}")
        return []

def _visible(slo: Dict[str, Any], user: Optional[Dict[str, Any]]) -> bool:
    if (slo.get("scope_type") or "global") != "repo" or not slo.get("scope_key"):
        return True
    try:
        from src.domains.insight.observability.overview import visible_repo_keys
        return set(visible_repo_keys(user or {}))
    except Exception:
        return set()

def _visible_set(user: Optional[Dict[str, Any]]) -> set:
    try:
        from src.domains.insight.observability.overview import visible_repo_keys
        return set(visible_repo_keys(user or {}))
    except Exception:
        return set()

def _visible_in(slo: Dict[str, Any], keys: set) -> bool:
    """L1 可见性：仓库范围的 SLO 只对可见该仓库的人出。"""
    if (slo.get("scope_type") or "global") != "repo" or not slo.get("scope_key"):
        return True
    sk = str(slo.get("scope_key") or "")
    return sk in keys or f"gitcode:{sk}" in keys

def _dims_from(slo: Dict[str, Any], global_scope: bool, visible_dims: List[str]) -> List[str]:
    if global_scope:
        return ["global"]
    if (slo.get("scope_type") or "global") == "repo" and slo.get("scope_key"):
        return [f"repo:{slo['scope_key']}"]
    return list(visible_dims)

_SLI_METRICS = {
    SLI_SUCCESS: ("task_done", "task_failed", "task_cancelled"),
    SLI_LATENCY: ("task_queue_wait_p95",),
}

def list_summaries(user: Optional[Dict[str, Any]] = None, global_scope: bool = False,
                   now: Optional[datetime] = None, repo: str = "") -> List[Dict[str, Any]]:
    now_val = now or _now()
    visible_set, visible_dims, repo_dims_fixed = _scope_context(user, global_scope, repo)
    entries: List[Tuple[Dict[str, Any], List[str], Optional[Tuple[Any, List[str]]]]] = []
    groups: Dict[Any, set] = {}
    for slo in list_slos(enabled_only=True):
        if not global_scope:
            if slo.get("sli_type") == SLI_AVAIL:
                continue
            if not _visible_in(slo, visible_set):
                continue
        if repo:
            dims = list(repo_dims_fixed or [])
        else:
            dims = _dims_from(slo, global_scope, visible_dims)
        start, end = window_of(slo, now_val)
        mets = _SLI_METRICS.get(slo.get("sli_type") or "")
        key: Optional[Tuple[Any, List[str]]] = None
        if mets and dims:
            gkey = (tuple(dims), _iso(start), _iso(end))
            groups.setdefault(gkey, set()).update(mets)
            key = (gkey, dims)
        entries.append((slo, dims, key))

    data_by_group: Dict[Any, Dict[str, List[Dict[str, Any]]]] = {}
    if groups:
        from src.domains.insight.observability import metric_rollup
        gkeys = list(groups.keys())
        specs: List[Dict[str, Any]] = []
        for dims_t, s_iso, e_iso in gkeys:
            _dt_s = _dt(s_iso)
            _dt_e = _dt(e_iso)
            specs.append({
                "metrics": list(groups[(dims_t, s_iso, e_iso)]),
                "dim_keys": list(dims_t),
                "start": _dt_s,
                "end": _dt_e,
                "resolution": _RES_HOUR,
            })
        valid_keys = [k for k, s in zip(gkeys, specs) if s["start"] is not None and s["end"] is not None]
        valid_specs = [s for s in specs if s["start"] is not None and s["end"] is not None]
        if valid_specs:
            results = metric_rollup.series_multi(valid_specs)
            for k, data in zip(valid_keys, results):
                data_by_group[k] = data

    out: List[Dict[str, Any]] = []
    for slo, dims, key in entries:
        data = data_by_group.get(key[0]) if key else None
        out.append(compute(slo, dims, now=now_val, allow_engine=bool(global_scope),
                           with_burn=False, rollup_data=data))
    return out

def detail(slo_id: int, user: Optional[Dict[str, Any]] = None, global_scope: bool = False,
           now: Optional[datetime] = None, repo: str = "") -> Optional[Dict[str, Any]]:
    slo = get_slo(slo_id)
    if not slo:
        return None
    if not slo.get("enabled") and not global_scope:
        return None
    if not global_scope:
        if slo.get("sli_type") == SLI_AVAIL:
            return None
        visible_set, visible_dims, repo_dims_fixed = _scope_context(user, False, repo)
        if not _visible_in(slo, visible_set):
            return None
        dims = list(repo_dims_fixed or []) if repo else _dims_from(slo, False, visible_dims)
    else:
        dims = scope_dims(slo, user=user, global_scope=True, repo=repo)
    return compute(slo, dims, now=now, allow_engine=bool(global_scope), with_burn=True)

def _sync_violation(slo: Dict[str, Any], summary: Dict[str, Any], now: datetime) -> str:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    state = str(summary.get("state") or "")
    firing = (state == STATE_BREACHED)
    dim = f"slo:{slo.get('id')}"
    repo_key = str(slo.get("scope_key") or "") if (slo.get("scope_type") or "") == "repo" else ""
    level = "user" if (slo.get("scope_type") or "") == "repo" else "platform"
    ts = _iso(now)
    result = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, status FROM obs_alert_events WHERE rule_name=? AND dim_key=?"
                      " ORDER BY id DESC LIMIT 1", (SLO_RULE_NAME, dim))
            row = c.fetchone()
            open_id = int(row[0]) if row and str(row[1]) == "firing" else 0
            if firing:
                if open_id:
                    c.execute("UPDATE obs_alert_events SET last_seen_at=?, value=?, threshold=?,"
                              " updated_at=? WHERE id=?",
                              (ts, float(summary.get("value") or 0),
                               float(summary.get("target") or 0), ts, open_id))
                    result = "firing"
                else:
                    c.execute("INSERT INTO obs_alert_events (rule_id, rule_name, level, severity,"
                              " status, source, metric, value, threshold, dim_key, repo_key,"
                              " first_fired_at, last_seen_at, created_at, updated_at)"
                              " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (SLO_RULE_ID, SLO_RULE_NAME, level,
                               "critical" if repo_key else "warning", "firing", "slo",
                               str(slo.get("sli_type") or ""), float(summary.get("value") or 0),
                               float(summary.get("target") or 0), dim, repo_key, ts, ts, ts, ts))
                    result = "firing"
            elif open_id:
                c.execute("UPDATE obs_alert_events SET status='resolved', resolved_at=?,"
                          " last_seen_at=?, updated_at=? WHERE id=?", (ts, ts, ts, open_id))
                result = "resolved"
            db.commit()
    except Exception as e:
        log.warning(f"slo violation sync failed (slo={slo.get('id')}): {e}")
    return result

_last_cleanup_hour: str = ""

def evaluate_all(now: Optional[datetime] = None) -> Dict[str, int]:
    global _last_cleanup_hour
    now = now or _now()
    bucket = now.replace(minute=0, second=0, microsecond=0)
    stats = {"evaluated": 0, "snapshots": 0, "firing": 0, "resolved": 0, "cleaned": 0}
    for slo in list_slos(enabled_only=True):
        dims = (["repo:" + str(slo.get("scope_key"))]
                if (slo.get("scope_type") or "") == "repo" and slo.get("scope_key")
                else ["global"])
        summary = compute(slo, dims, now=now, allow_engine=True, with_burn=False)
        stats["evaluated"] += 1
        if write_snapshot(summary, bucket):
            stats["snapshots"] += 1
        r = _sync_violation(slo, summary, now)
        if r in ("firing", "resolved"):
            stats[r] += 1
    hour_key = _iso(bucket)
    if hour_key != _last_cleanup_hour:
        stats["cleaned"] = cleanup_snapshots(now=now)
        _last_cleanup_hour = hour_key
    return stats

def cleanup_snapshots(now: Optional[datetime] = None, keep_days: int = 90) -> int:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    cutoff = _iso((now or _now()) - timedelta(days=max(1, int(keep_days))))
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM obs_slo_snapshots WHERE bucket_start < ?", (cutoff,))
            n = int(c.rowcount or 0)
            db.commit()
        return n
    except Exception as e:
        log.warning(f"slo snapshot cleanup failed: {e}")
        return 0

from src.kernel.repo_key import repo_key_candidates
