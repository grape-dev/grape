from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log

GAP_MAX_STALE_SEC = 7 * 24 * 3600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _dt(raw: Any) -> Optional[datetime]:
    try:
        s = str(raw or "").strip().replace("Z", "+00:00")
        if not s:
            return None
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _gap_rules() -> List[Dict[str, Any]]:
    from src.domains.insight.observability import alerts as al
    return [r for r in al.list_rules()
            if (r.get("kind") or "metric") == "gap" and int(r.get("enabled") or 0) == 1]



def probe_all(open_cache=None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"gap_fired": 0, "gap_resolved": 0, "gap_evaluated": 0, "events": []}
    try:
        rules = _gap_rules()
    except Exception as e:
        log.warning(f"obs gap: load rules failed: {e}")
        return out
    if not rules:
        return out
    for r in rules:
        target = str(r.get("metric") or "")
        try:
            if target == "gap_runtime":
                f, v, ev, events = _probe_runtimes(r, open_cache)
            elif target == "gap_repo":
                f, v, ev, events = _probe_repos(r, open_cache)
            elif target in ("gap_logs_last_seen_at", "gap_logs_last_seen", "gap_logs"):
                f, v, ev, events = _probe_logs(r, open_cache)
            else:
                continue
            out["gap_fired"] += f
            out["gap_resolved"] += v
            out["gap_evaluated"] += ev
            out["events"].extend(events)
        except Exception as e:
            log.warning(f"obs gap probe {target} failed: {e}")
    if out["gap_fired"] or out["gap_resolved"]:
        log.info(f"obs gap: { {k: v for k, v in out.items() if k != 'events'} }")
    return out


def _new_gap_event(rule: Dict[str, Any], metric: str, dim: str, repo_key: str,
                   value: float, thr: float, first_fired_at: str, now_iso: str,
                   ev_id: int, open_cache=None) -> Dict[str, Any]:
    ev = {"id": ev_id, "rule_name": rule.get("name") or "", "level": rule.get("level") or "user",
          "severity": rule.get("severity") or "warning", "metric": metric,
          "value": float(value), "threshold": float(thr), "dim_key": dim,
          "repo_key": repo_key or "", "metric_name": metric, "detail": "",
          "first_fired_at": first_fired_at, "silenced_until": ""}
    if open_cache is not None and ev_id:
        open_cache[(int(rule["id"]), dim)] = {
            "id": ev_id, "dim_key": dim, "repo_key": repo_key or "",
            "first_fired_at": first_fired_at, "last_seen_at": now_iso,
            "value": float(value), "silenced_until": "", "last_notified_at": "",
            "escalated_at": "", "notify_deferred": 0, "notify_count": 0,
        }
    return ev


def _insert_gap_event(c, rule: Dict[str, Any], metric: str, dim: str, repo_key: str,
                      value: float, thr: float, first_fired_at: str, now: datetime,
                      open_cache=None) -> tuple:
    c.execute(
        "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status,"
        " source, metric, value, threshold, dim_key, repo_key, first_fired_at,"
        " last_seen_at) VALUES (?,?,?,?,'firing','gap',?,?,?,?,?,?,?)",
        (int(rule["id"]), rule["name"], rule.get("level") or "user",
         rule.get("severity") or "warning", metric, round(value, 1), thr, dim,
         repo_key or "", first_fired_at, _iso(now)))
    ev_id = int(getattr(c, "lastrowid", 0) or 0)
    ev = _new_gap_event(rule, metric, dim, repo_key or "", round(value, 1), thr,
                        first_fired_at, _iso(now), ev_id, open_cache)
    return ev_id, ev


def _touch_open_event(c, open_ev: Dict[str, Any], value: float, now: datetime,
                      rule_id: int, dim: str, open_cache=None) -> None:
    now_iso = _iso(now)
    c.execute("UPDATE obs_alert_events SET value=?, last_seen_at=?, updated_at=?"
              " WHERE id=?", (round(value, 1), now_iso, now_iso, open_ev["id"]))
    if open_cache is not None:
        cached = open_cache.get((int(rule_id), dim))
        if cached is not None:
            cached["value"] = round(value, 1)
            cached["last_seen_at"] = now_iso


def _hold_for_escalation(c, rule: Dict[str, Any], open_ev: Optional[Dict[str, Any]],
                         dim: str, value: Optional[float], now: datetime,
                         open_cache=None) -> bool:
    from src.domains.insight.observability import alerts as al
    if open_ev is None or not al.escalation_pending(rule, open_ev, now):
        return False
    if value is not None:
        _touch_open_event(c, open_ev, value, now, int(rule["id"]), dim, open_cache)
    return True


def _probe_runtimes(rule: Dict[str, Any], open_cache=None) -> tuple:
    from src.domains.insight.observability import alerts as al
    from src.domains.runtime import public as rt_public
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    thr = float(rule.get("threshold") or 900)
    now = _now()
    fired = resolved = evaluated = 0
    events: List[Dict[str, Any]] = []
    rows: List[tuple] = []
    try:
        rows = rt_public.runtime_credentials_gap_rows_any()
    except Exception as e:
        log.warning(f"obs gap runtime list failed: {e}")
        return 0, 0, 0, events

    seen: List[str] = []
    with db_lock:
        c = db.cursor()
        for rid, device, name, last_seen, repo_key, _org_id, _scope, device_state in rows:
            evaluated += 1
            dim = f"runtime:{int(rid)}"
            seen.append(dim)
            ls = _dt(last_seen)
            open_ev = al._open_event(c, int(rule["id"]), dim, open_cache)
            if str(device_state or "active") in ("offline_pending", "retired"):
                silent_val = (now - ls).total_seconds() if ls is not None else None
                if not _hold_for_escalation(c, rule, open_ev, dim, silent_val, now, open_cache):
                    if al._resolve_open(c, int(rule["id"]), dim, now, open_cache):
                        resolved += 1
                continue
            if ls is None:
                if al._resolve_open(c, int(rule["id"]), dim, now, open_cache):
                    resolved += 1
                continue
            silent_sec = (now - ls).total_seconds()
            if silent_sec > GAP_MAX_STALE_SEC:
                if not _hold_for_escalation(c, rule, open_ev, dim, silent_sec, now, open_cache):
                    if al._resolve_open(c, int(rule["id"]), dim, now, open_cache):
                        resolved += 1
                continue
            if silent_sec > thr:
                silent_since = ls + timedelta(seconds=thr)
                if open_ev is None:
                    ev_id, ev = _insert_gap_event(
                        c, rule, "gap_runtime", dim, repo_key or "", silent_sec, thr,
                        _iso(silent_since), now, open_cache)
                    fired += 1
                    if ev_id:
                        events.append(ev)
                    log.info(f"obs gap: 设备静默 {device or name or rid} "
                             f"最后上报 {last_seen}（已 {silent_sec / 60:.0f} 分钟）")
                else:
                    _touch_open_event(c, open_ev, silent_sec, now,
                                      int(rule["id"]), dim, open_cache)
            elif al._resolve_open(c, int(rule["id"]), dim, now, open_cache):
                resolved += 1
        c.execute("SELECT dim_key FROM obs_alert_events WHERE rule_id=? AND status='firing'",
                  (int(rule["id"]),))
        for (dim_key,) in c.fetchall():
            if dim_key not in seen and al._resolve_open(c, int(rule["id"]), dim_key, now, open_cache):
                resolved += 1
        db.commit()
    return fired, resolved, evaluated, events


def _probe_repos(rule: Dict[str, Any], open_cache=None) -> tuple:
    from src.domains.insight.observability import alerts as al
    from src.domains.runtime import public as rt_public
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    thr = float(rule.get("threshold") or 3600)
    active_window = float(rule.get("window_sec") or 21600)
    now = _now()
    events: List[Dict[str, Any]] = []
    rows: List[tuple] = []
    try:
        rows = rt_public.agent_task_activity_rows_any()
    except Exception as e:
        log.warning(f"obs gap repo list failed: {e}")
        return 0, 0, 0, events

    last_act: Dict[str, datetime] = {}
    for repo_key, created_at, started_at, completed_at in rows:
        for raw in (completed_at, started_at, created_at):
            dt = _dt(raw)
            if dt and (repo_key not in last_act or dt > last_act[repo_key]):
                last_act[repo_key] = dt

    fired = resolved = evaluated = 0
    seen: List[str] = []
    with db_lock:
        c = db.cursor()
        for repo_key, dt in last_act.items():
            evaluated += 1
            dim = f"repo:{repo_key}"
            seen.append(dim)
            idle = (now - dt).total_seconds()
            active_recently = idle <= active_window
            silent = idle > thr
            open_ev = al._open_event(c, int(rule["id"]), dim, open_cache)
            if active_recently and silent:
                if open_ev is None:
                    ev_id, ev = _insert_gap_event(
                        c, rule, "gap_repo", dim, repo_key, idle, thr,
                        _iso(dt + timedelta(seconds=thr)), now, open_cache)
                    fired += 1
                    if ev_id:
                        events.append(ev)
                    log.info(f"obs gap: 仓库静默 {repo_key} 最后活动 {_iso(dt)}"
                             f"（已 {idle / 60:.0f} 分钟无任务活动）")
                else:
                    _touch_open_event(c, open_ev, idle, now,
                                      int(rule["id"]), dim, open_cache)
            else:
                if al._resolve_open(c, int(rule["id"]), dim, now, open_cache):
                    resolved += 1
        c.execute("SELECT dim_key FROM obs_alert_events WHERE rule_id=? AND status='firing'",
                  (int(rule["id"]),))
        for (dim_key,) in c.fetchall():
            if dim_key not in seen and al._resolve_open(c, int(rule["id"]), dim_key, now, open_cache):
                resolved += 1
        db.commit()
    return fired, resolved, evaluated, events


def _probe_logs(rule: Dict[str, Any], open_cache=None) -> tuple:
    from src.domains.insight.observability import alerts as al
    from src.domains.runtime import public as rt_public
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    thr = float(rule.get("threshold") or 900)
    lookback = max(thr, float(rule.get("window_sec") or 0))
    now = _now()
    cutoff = now - timedelta(seconds=lookback)
    events: List[Dict[str, Any]] = []
    fired = resolved = evaluated = 0
    dim = "logs"
    try:
        has_terminal = bool(rt_public.agent_tasks_terminal_any(cutoff.isoformat()))
    except Exception as e:
        log.warning(f"obs gap logs terminal list failed: {e}")
        return 0, 0, 0, events

    with db_lock:
        c = db.cursor()
        c.execute("SELECT MAX(ts) FROM obs_log")
        row = c.fetchone()
        latest = _dt(row[0]) if row and row[0] else None
        evaluated = 1
        open_ev = al._open_event(c, int(rule["id"]), dim, open_cache)
        stale_sec = (now - latest).total_seconds() if latest is not None else None
        stale = latest is not None and stale_sec is not None and stale_sec > thr
        if stale and has_terminal:
            value = stale_sec if stale_sec is not None else thr
            first_fired_at = _iso(latest + timedelta(seconds=thr)) if latest is not None else _iso(cutoff)
            if open_ev is None:
                ev_id, ev = _insert_gap_event(
                    c, rule, "gap_logs_last_seen_at", dim, "", value, thr,
                    first_fired_at, now, open_cache)
                fired += 1
                if ev_id:
                    events.append(ev)
                log.info(f"obs gap: 日志流静默 {stale_sec / 60:.0f} 分钟且窗口内有任务终态")
            else:
                _touch_open_event(c, open_ev, value, now, int(rule["id"]), dim, open_cache)
        elif al._resolve_open(c, int(rule["id"]), dim, now, open_cache):
            resolved += 1
        db.commit()
    return fired, resolved, evaluated, events



def silent_targets(include_retired: bool = True) -> Dict[str, Any]:
    from src.domains.runtime import public as rt_public
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    now = _now()
    runtimes: List[Dict[str, Any]] = []
    try:
        for (rid, name, device, scope, owner, org_id, last_seen, status,
             repo_key, device_state) in rt_public.runtime_credentials_silent_rows_any():
            ls = _dt(last_seen)
            if ls is None:
                runtimes.append({"id": int(rid), "name": name or "", "device_name": device or "",
                                 "scope": scope or "", "owner_name": owner or "",
                                 "org_id": str(org_id or ""), "last_seen_at": "",
                                 "silent_sec": None, "never_reported": True,
                                 "beyond_retire_window": False, "repo_key": repo_key or "",
                                 "status": status or "", "device_state": device_state or "active"})
                continue
            silent = (now - ls).total_seconds()
            runtimes.append({"id": int(rid), "name": name or "", "device_name": device or "",
                             "scope": scope or "", "owner_name": owner or "",
                             "org_id": str(org_id or ""), "last_seen_at": _iso(ls),
                             "silent_sec": round(silent, 1), "never_reported": False,
                             "beyond_retire_window": silent > GAP_MAX_STALE_SEC,
                             "repo_key": repo_key or "", "status": status or "",
                             "device_state": device_state or "active"})
    except Exception as e:
        log.warning(f"obs gap silent_targets runtime failed: {e}")

    repos: List[Dict[str, Any]] = []
    for r in _gap_rules():
        if str(r.get("metric") or "") != "gap_repo":
            continue
        try:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT dim_key, value, repo_key, first_fired_at FROM obs_alert_events"
                          " WHERE rule_id=? AND status='firing' ORDER BY value DESC",
                          (int(r["id"]),))
                for dim_key, value, repo_key, first in c.fetchall():
                    repos.append({"dim_key": dim_key, "repo_key": repo_key or "",
                                  "silent_sec": value, "since": first})
        except Exception as e:
            log.warning(f"obs gap silent_targets repo failed: {e}")
        break
    if not include_retired:
        runtimes = [x for x in runtimes if not x.get("beyond_retire_window")]
    runtimes.sort(key=lambda x: (x.get("silent_sec") is None, -(x.get("silent_sec") or 0)))
    return {"runtimes": runtimes, "repos": repos, "generated_at": _iso(now),
            "retire_window_sec": GAP_MAX_STALE_SEC}
