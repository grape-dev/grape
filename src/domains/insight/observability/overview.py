
from __future__ import annotations

import statistics

from datetime import datetime, timedelta, timezone

from typing import Any, Dict, List, Optional, Tuple

from src.kernel.time_utils import normalize_event_time
from src.domains.insight.observability.llm_usage import effective_model

RANGE_SPECS: Dict[str, Tuple[int, int]] = {
    "1h":  (3600,        60),
    "6h":  (6 * 3600,    300),
    "24h": (24 * 3600,   1800),
    "7d":  (7 * 86400,   10800),
}

DEFAULT_RANGE = "24h"

_COARSE_WINDOW_MARGIN_SECONDS = 8 * 3600

class RepoNotVisible(Exception):
    pass

def _repo_dim(repo_key: str) -> str:
    return f"repo:{repo_key}"

def _dt(raw: Any) -> Optional[datetime]:
    s = normalize_event_time(raw)
    if not s or not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

def _bucket_start(ts: datetime, start: datetime, bucket: int) -> datetime:
    delta = int((ts - start).total_seconds())
    return start + timedelta(seconds=(delta // bucket) * bucket)

def _p95(values: List[float]) -> float:
    if not values:
        return 0.0
    vs = sorted(values)
    idx = max(0, min(len(vs) - 1, int(round(0.95 * (len(vs) - 1)))))
    return round(vs[idx], 1)

def _raise_lock_timeout(exc: BaseException) -> None:
    from src.kernel.db_lock_metrics import LockAcquireTimeout
    if isinstance(exc, LockAcquireTimeout):
        raise exc


def is_personal_scope(org_id: str) -> bool:
    _org = str(org_id or "")
    if not _org or _org == "0":
        return True
    try:
        from src.domains.mgmt.public import is_org_personal
        return bool(is_org_personal(_org))
    except Exception as e:
        log.warning(f"obs is_personal_scope({_org!r}) failed, fall back to team scope: {e}")
        return False


def visible_repo_keys(user: Dict[str, Any]) -> List[str]:
    """调用者可见的仓库 key 列表（gitcode:/github: 前缀）。只读缓存，不触发 VCS 同步。

    与 `/repos/member` 同源：user_repos 缓存 + 组织隔离（非个人组织只显示本组织已托管的）。
    缓存为空 → 返回空列表（不降级为"全部可见"，否则等于没有边界）。
    """
    uid = str(user.get("id") or "")
    if not uid:
        return []
    try:
        from src.domains.mgmt.public import get_user_repos
        from src.domains.mgmt.public import _filter_repos
        from src.domains.mgmt.public import org_managed_repos
        from src.domains.mgmt.public import list_owned_managed_repos
    except Exception:
        return []
    org_id = str(user.get("org_id") or "")
    _is_personal = is_personal_scope(org_id)
    _filt_org = 0 if _is_personal else org_id
    keys: set[str] = set()
    _managed_fallback = True
    try:
        cached = get_user_repos(uid) or []
    except Exception as e:
        _raise_lock_timeout(e)
        log.warning(f"obs visible_repo_keys cache read failed user={uid}: {e}")
        cached = []
    if cached:
        if _is_personal:
            keys |= {str((r or {}).get("repo_key") or "") for r in cached}
        else:
            try:
                rows = _filter_repos(uid, cached, org_id=_filt_org)
                keys |= {str((r or {}).get("repo_key") or "") for r in rows}
                _managed_fallback = False
            except Exception as e:
                _raise_lock_timeout(e)
                log.warning(f"obs visible_repo_keys org filter failed user={uid}: {e}")
    if _managed_fallback:
        try:
            _scope_org = "" if _is_personal else org_id
            keys |= {str((r or {}).get("repo_key") or "") for r in org_managed_repos(uid, _scope_org)}
        except Exception as e:
            _raise_lock_timeout(e)
            log.warning(f"obs visible_repo_keys org managed fallback failed user={uid}: {e}")
    if _is_personal:
        try:
            _names = [user.get("username") or "", user.get("gitcode_id") or ""]
            keys |= set(list_owned_managed_repos([n for n in _names if n]))
        except Exception as e:
            _raise_lock_timeout(e)
            log.warning(f"obs visible_repo_keys owned fallback failed user={uid}: {e}")
    return sorted({k for k in keys if k})

def is_repo_visible(user: Dict[str, Any], repo_key: str) -> bool:
    """Whether caller can see repo_key under the same visibility rules used by queries."""
    try:
        _scope_keys(user, repo_key)
        return True
    except RepoNotVisible:
        return False
    except Exception as e:  # noqa: BLE001 - visibility lookup failure is fail-closed
        try:
            from src.kernel.config import log
            log.warning(f"overview.is_repo_visible failed for {repo_key}: {e}")
        except Exception:
            pass
        return False


def _scope_keys(user: Dict[str, Any], repo: str) -> List[str]:
    visible = visible_repo_keys(user)
    if not repo:
        return visible
    from src.kernel.repo_key import to_repo_key
    want = set(repo_key_candidates(to_repo_key(repo)))
    hit = sorted(want & set(visible))
    if not hit:
        raise RepoNotVisible(repo)
    return hit

def _cred_visibility(user: Dict[str, Any], repo_keys: List[str]) -> Tuple[str, List[Any]]:
    _uname = user.get("username") or ""
    org_id = str(user.get("org_id") or "")
    _is_personal = is_personal_scope(org_id)
    if org_id and not _is_personal:
        return " AND org_id=?", [org_id]
    if repo_keys:
        ph = ",".join("?" * len(repo_keys))
        return f" AND (scope='global' OR (scope='user' AND owner_name=?) OR repo_key IN ({ph}))", \
               [_uname, *repo_keys]
    return " AND (scope='global' OR (scope='user' AND owner_name=?))", [_uname]

_TASK_COLUMNS = ("id", "status", "repo_key", "agent_type", "created_at", "started_at", "completed_at")


def _fetch_tasks(repo_keys: List[str], since: str = "") -> Tuple[List[Dict[str, Any]], bool]:
    if not repo_keys:
        return [], True
    from src.domains.runtime.public import obs_overview_task_rows_any
    try:
        rows = obs_overview_task_rows_any(repo_keys, since=since)
    except Exception as e:
        log.warning(f"obs overview: task rows failed: {e}")
        return [], False
    return [dict(zip(_TASK_COLUMNS, r)) for r in rows], True

def _fetch_usage(repo_keys: List[str], since: str = "") -> Tuple[List[Dict[str, Any]], bool]:
    if not repo_keys:
        return [], True
    out: List[Dict[str, Any]] = []
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        ph = ",".join("?" * len(repo_keys))
        args: List[Any] = list(repo_keys)
        sql = (
            "SELECT substr(created_at, 1, 19) AS bk,"
            " CASE WHEN substr(created_at, 11, 1) = 'T' THEN substr(created_at, 20) ELSE '' END AS tz,"
            " model_key, model_raw, source,"
            " COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0),"
            " COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(cache_write_tokens), 0),"
            " COALESCE(SUM(reasoning_tokens), 0)"
            f" FROM obs_llm_usage WHERE repo_key IN ({ph})"
        )
        if since:
            sql += " AND created_at >= ?"
            args.append(since)
        sql += " GROUP BY bk, tz, model_key, model_raw, source"
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(args))
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"obs overview: usage rows failed: {e}")
        return [], False
    for bk, tz, model_key, model_raw, source, i_in, i_out, i_cr, i_cw, i_rz in rows:
        out.append({
            "created_at": f"{bk}{tz or ''}",
            "model_key": model_key, "model_raw": model_raw, "source": source,
            "input_tokens": i_in, "output_tokens": i_out,
            "cache_read_tokens": i_cr, "cache_write_tokens": i_cw,
            "reasoning_tokens": i_rz,
        })
    return out, True

def _fetch_engines(user: Dict[str, Any], repo_keys: List[str]) -> Tuple[int, int, bool]:
    org_id = str(user.get("org_id") or "")
    _is_personal = is_personal_scope(org_id)
    from src.domains.runtime.public import obs_overview_credential_status_rows_any
    try:
        from src.domains.runtime.public import derive_runtime_health
    except Exception:
        derive_runtime_health = None
    try:
        rows = obs_overview_credential_status_rows_any(
            org_id=org_id, personal_org=_is_personal,
            uname=user.get("username") or "", repo_keys=repo_keys)
    except Exception as e:
        log.warning(f"obs overview: credential rows failed: {e}")
        return 0, 0, False
    now = datetime.now(timezone.utc)
    _now_ts = now.timestamp()
    total = online = 0
    for status, last_seen in rows:
        total += 1
        if derive_runtime_health is not None:
            try:
                if derive_runtime_health(status or "offline", last_seen, _now_ts) == "online":
                    online += 1
            except Exception:
                pass
        elif (status or "") == "online":
            online += 1
    return online, total, True


_STALE_ATTRIBUTION_WINDOW_SECONDS = 600.0


def _stale_reason() -> str:
    try:
        from src.kernel.gsb import metrics as _gsb_metrics
        snapshot = _gsb_metrics.write_ambiguous_snapshot(
            window_seconds=_STALE_ATTRIBUTION_WINDOW_SECONDS)
        if int(snapshot.get("total") or 0) > 0:
            return "event_write_failure"
    except Exception as e:
        log.debug(f"obs overview: stale reason probe failed: {e}")
    return "rollup_lag"


def build_overview(user: Dict[str, Any], repo: str = "", range_str: str = DEFAULT_RANGE) -> Dict[str, Any]:
    if range_str not in RANGE_SPECS:
        range_str = DEFAULT_RANGE
    span, bucket = RANGE_SPECS[range_str]
    now = datetime.now(timezone.utc)
    start = now - timedelta(seconds=span)

    repo_keys = _scope_keys(user, repo)
    from src.kernel.time_utils import db_now_str
    _since = db_now_str(-(span + _COARSE_WINDOW_MARGIN_SECONDS))
    tasks, tasks_ok = _fetch_tasks(repo_keys, _since)
    usage, usage_ok = _fetch_usage(repo_keys, since=_since)
    engines_online, engines_total, engines_ok = _fetch_engines(user, repo_keys)

    degraded: List[str] = []
    if not tasks_ok:
        degraded.append("tasks")
    if not usage_ok:
        degraded.append("tokens")
    if not engines_ok:
        degraded.append("engines")

    nbuckets = max(1, span // bucket)
    buckets = [start + timedelta(seconds=i * bucket) for i in range(nbuckets)]
    bx = {b.isoformat(): i for i, b in enumerate(buckets)}
    completed = [0] * nbuckets
    failed = [0] * nbuckets
    cancelled = [0] * nbuckets

    queue_depth = 0
    finished_in_window: List[Dict[str, Any]] = []
    durations: List[float] = []
    for t in tasks:
        st = (t.get("status") or "").lower()
        if st in ("queued", "dispatched"):
            queue_depth += 1
        cdt = _dt(t.get("created_at"))
        if cdt and start <= cdt <= now:
            i = bx.get(_bucket_start(cdt, start, bucket).isoformat())
            if i is not None:
                if st == "completed":
                    completed[i] += 1
                elif st == "failed":
                    failed[i] += 1
                elif st == "cancelled":
                    cancelled[i] += 1
        fdt = _dt(t.get("completed_at"))
        if fdt and start <= fdt <= now:
            finished_in_window.append(t)
            sdt = _dt(t.get("started_at"))
            if sdt:
                durations.append((fdt - sdt).total_seconds())

    done = sum(1 for t in finished_in_window if (t.get("status") or "").lower() == "completed")
    bad = sum(1 for t in finished_in_window
              if (t.get("status") or "").lower() in ("failed", "cancelled"))
    success_rate = round(done * 100.0 / (done + bad), 1) if (done + bad) else 0.0

    rate = []
    for i in range(nbuckets):
        tot = completed[i] + failed[i] + cancelled[i]
        rate.append(round(completed[i] * 100.0 / tot, 1) if tot else None)

    t_in = [0] * nbuckets
    t_out = [0] * nbuckets
    t_cache = [0] * nbuckets
    model_agg: Dict[str, int] = {}
    tokens_total = 0
    for u in usage:
        cdt = _dt(u.get("created_at"))
        _i = None
        if cdt and start <= cdt <= now:
            _i = bx.get(_bucket_start(cdt, start, bucket).isoformat())
        i_in = int(u.get("input_tokens") or 0)
        i_out = int(u.get("output_tokens") or 0)
        i_c = int(u.get("cache_read_tokens") or 0) + int(u.get("cache_write_tokens") or 0)
        i_r = int(u.get("reasoning_tokens") or 0)
        if _i is None:
            continue
        tot = i_in + i_out + i_c + i_r
        tokens_total += tot
        mk = effective_model(u.get("model_key"), u.get("model_raw"))
        model_agg[mk] = model_agg.get(mk, 0) + tot
        t_in[_i] += i_in
        t_out[_i] += i_out + i_r
        t_cache[_i] += i_c

    model_share = []
    for mk, tot in sorted(model_agg.items(), key=lambda kv: -kv[1])[:8]:
        model_share.append({
            "model": mk, "tokens": tot,
            "share": round(tot * 100.0 / tokens_total, 1) if tokens_total else 0,
        })

    charts = {
        "task_outcome": {
            "buckets": [b.isoformat() for b in buckets],
            "completed": completed, "failed": failed, "cancelled": cancelled, "rate": rate,
        },
        "token_trend": {
            "buckets": [b.isoformat() for b in buckets],
            "input": t_in, "output": t_out, "cache": t_cache,
        },
        "model_share": model_share,
        "source": "live",
    }
    _rollup_used = False
    _rollup_considered = len(repo_keys) <= 200
    try:
        from src.domains.insight.observability import metric_rollup
        dims = [_repo_dim(k) for k in repo_keys] if _rollup_considered else []
        rolled = metric_rollup.overview_trends(dims, start, bucket, nbuckets) if dims else None
        if rolled:
            charts["task_outcome"] = rolled["task_outcome"]
            charts["token_trend"] = rolled["token_trend"]
            charts["source"] = "rollup"
            _rollup_used = True
    except Exception as e:
        log.warning(f"obs overview: rollup trends failed, fallback to live: {e}")

    if _rollup_considered and repo_keys and not _rollup_used:
        charts["stale_reason"] = _stale_reason()

    return {
        "range": range_str,
        "bucket_seconds": bucket,
        "generated_at": now.isoformat(),
        "scope": {
            "repo": repo or "",
            "repos": len(repo_keys),
            "restricted": True,
        },
        "kpis": {
            "queue_depth": queue_depth,
            "success_rate": success_rate,
            "p95_duration_s": _p95(durations),
            "engines_online": engines_online,
            "engines_total": engines_total,
            "tokens": tokens_total,
        },
        "degraded": degraded,
        "charts": charts,
    }

from src.kernel.config import log

from src.kernel.repo_key import repo_key_candidates
