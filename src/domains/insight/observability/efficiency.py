import re
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

_CST = timezone(timedelta(hours=8))

_CLOSED_STATUSES = ("completed", "cancelled")

AGING_BUCKETS = [
    ("<1小时", 1.0),
    ("1-4小时", 4.0),
    ("4-8小时", 8.0),
    ("8-24小时", 24.0),
    ("1-3天", 24.0 * 3),
    ("3-7天", 24.0 * 7),
    ("1-2周", 24.0 * 14),
    (">2周", None),
]

DELIVERY_BUCKETS_MIN = [
    ("<1分钟", 1.0),
    ("1-5分钟", 5.0),
    ("5-15分钟", 15.0),
    ("15-60分钟", 60.0),
    ("1-3小时", 180.0),
    (">3小时", None),
]



def parse_local_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S"):
            try:
                return datetime.strptime(s[:19], fmt)
            except ValueError:
                continue
        return None
    if d.tzinfo is not None:
        d = d.astimezone(_CST).replace(tzinfo=None)
    return d



def week_start(d: datetime) -> datetime:
    return (d - timedelta(days=d.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)


def iso_week_label(d: datetime) -> str:
    iso = d.isocalendar()
    return "%d-W%02d" % (iso[0], iso[1])


def short_week_label(d: datetime) -> str:
    return "W%02d" % d.isocalendar()[1]


def _percentile(values: Sequence[float], q: float) -> Optional[float]:
    if not values:
        return None
    vs = sorted(values)
    idx = max(0, min(len(vs) - 1, int(round(q * (len(vs) - 1)))))
    return float(vs[idx])


def _hours_to_days(hours: Optional[float]) -> Optional[float]:
    if hours is None:
        return None
    return round(float(hours) / 24.0, 1)


def _bucketize(values: Sequence[float], buckets) -> List[Dict[str, Any]]:
    out = [{"label": label, "count": 0} for label, _ in buckets]
    for v in values:
        for i, (_, upper) in enumerate(buckets):
            if upper is None or v <= upper:
                out[i]["count"] += 1
                break
    return out



def _fetch_issue_rows(c, repo_keys: Sequence[str]):
    from src.domains.runtime import public as runtime_public

    return runtime_public.efficiency_issue_rows(repo_keys, cursor=c)



def build_summary(rows, now: datetime) -> Dict[str, Any]:
    created_total = 0
    completed_total = 0
    open_total = 0
    unassigned = 0
    last_created = None
    for status, created_at, completed_at, created_by, assignee, _uid in rows:
        created_total += 1
        c_at = parse_local_ts(created_at)
        if c_at and (last_created is None or c_at > last_created):
            last_created = c_at
        if status == "completed" and parse_local_ts(completed_at):
            completed_total += 1
        if status not in _CLOSED_STATUSES:
            open_total += 1
            if not (created_by or "").strip() and not (assignee or "").strip():
                unassigned += 1
    stale_days = None
    if last_created:
        stale_days = round((now - last_created).total_seconds() / 86400.0, 1)
    return {
        "created_total": created_total,
        "completed_total": completed_total,
        "open_total": open_total,
        "unassigned": unassigned,
        "last_issue_at": last_created.strftime("%Y-%m-%d %H:%M:%S") if last_created else None,
        "stale_days": stale_days,
        "stale": bool(stale_days is not None and stale_days > 3),
    }


def build_throughput(rows, now: datetime, weeks: int = 12) -> Dict[str, Any]:
    created_ts: List[datetime] = []
    completed_ts: List[datetime] = []
    for status, created_at, completed_at, *_rest in rows:
        c_at = parse_local_ts(created_at)
        if c_at:
            created_ts.append(c_at)
        if status == "completed":
            d_at = parse_local_ts(completed_at)
            if d_at:
                completed_ts.append(d_at)
    created_ts.sort()
    completed_ts.sort()

    cur_week = week_start(now)
    starts = [cur_week - timedelta(weeks=weeks - 1 - i) for i in range(weeks)]
    labels = [short_week_label(s) for s in starts]
    created_per = [0] * weeks
    completed_per = [0] * weeks
    backlog_per = [0] * weeks

    for i, s in enumerate(starts):
        e = s + timedelta(weeks=1)
        created_per[i] = bisect_right(created_ts, e - timedelta(microseconds=1)) - \
            bisect_right(created_ts, s - timedelta(microseconds=1))
        completed_per[i] = bisect_right(completed_ts, e - timedelta(microseconds=1)) - \
            bisect_right(completed_ts, s - timedelta(microseconds=1))
        backlog_per[i] = max(
            0,
            bisect_right(created_ts, e - timedelta(microseconds=1)) -
            bisect_right(completed_ts, e - timedelta(microseconds=1)),
        )

    return {
        "weeks": labels,
        "week_labels_full": [iso_week_label(s) for s in starts],
        "created": created_per,
        "completed": completed_per,
        "backlog": backlog_per,
    }


def build_net_flow(rows, now: datetime, throughput: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    tp = throughput or build_throughput(rows, now)
    created = tp["created"]
    completed = tp["completed"]
    backlog = tp["backlog"]
    week_created = created[-1] if created else 0
    week_completed = completed[-1] if completed else 0
    last4 = sum(created[-4:]) - sum(completed[-4:]) if created else 0
    trend = "flat"
    if len(backlog) >= 5:
        delta = backlog[-1] - backlog[-5]
        if delta > 0:
            trend = "up"
        elif delta < 0:
            trend = "down"
    return {
        "week": tp["week_labels_full"][-1] if tp.get("week_labels_full") else iso_week_label(now),
        "week_created": week_created,
        "week_completed": week_completed,
        "week_net": week_created - week_completed,
        "last4_weeks_net": last4,
        "backlog": backlog[-1] if backlog else 0,
        "backlog_trend": trend,
    }


def build_aging(rows, now: datetime, threshold_days: int = 7) -> Dict[str, Any]:
    ages_hours: List[float] = []
    over_threshold = 0
    open_total = 0
    for status, created_at, _completed, *_rest in rows:
        if status in _CLOSED_STATUSES:
            continue
        c_at = parse_local_ts(created_at)
        if not c_at:
            continue
        open_total += 1
        age_h = (now - c_at).total_seconds() / 3600.0
        if age_h < 0:
            continue
        ages_hours.append(age_h)
        if age_h > threshold_days * 24:
            over_threshold += 1
    return {
        "open": open_total,
        "threshold_days": threshold_days,
        "over_threshold": over_threshold,
        "p50_days": _hours_to_days(_percentile(ages_hours, 0.50)),
        "p90_days": _hours_to_days(_percentile(ages_hours, 0.90)),
        "buckets": _bucketize(ages_hours, AGING_BUCKETS),
        "sample": len(ages_hours),
    }


def build_cycle_time(rows) -> Dict[str, Any]:
    values_days: List[float] = []
    dirty = 0
    for status, created_at, completed_at, *_rest in rows:
        if status != "completed":
            continue
        c_at = parse_local_ts(created_at)
        d_at = parse_local_ts(completed_at)
        if not c_at or not d_at:
            continue
        delta = (d_at - c_at).total_seconds() / 86400.0
        if delta < 0:
            dirty += 1
            continue
        values_days.append(delta)
    bucket_bounds = [
        ("<1天", 1.0), ("1-3天", 3.0), ("3-7天", 7.0),
        ("1-2周", 14.0), ("2-4周", 28.0), (">4周", None),
    ]
    values_hours = [v * 24.0 for v in values_days]
    p90_h = _percentile(values_hours, 0.90)
    if p90_h is not None and p90_h < 1.0:
        unit, scale = "minutes", 1.0 / 60.0
    elif p90_h is not None and p90_h < 24.0:
        unit, scale = "hours", 1.0
    else:
        unit, scale = "days", 24.0
    return {
        "unit": unit,
        "p50": round(_percentile(values_hours, 0.50) / scale, 1) if values_hours else None,
        "p75": round(_percentile(values_hours, 0.75) / scale, 1) if values_hours else None,
        "p90": round(p90_h / scale, 1) if p90_h is not None else None,
        "sample": len(values_days),
        "dirty_skipped": dirty,
        "buckets": _bucketize(values_days, bucket_bounds),
    }



_BOT_NAME_RE = re.compile(r"(?:^|[-_])bot$", re.IGNORECASE)

UNASSIGNED_LABEL = "未分配"


def is_bot_name(name: str, bot_names: Sequence[str] = ()) -> bool:
    n = (name or "").strip()
    if not n:
        return False
    if n in set(bot_names or ()):
        return True
    return bool(_BOT_NAME_RE.search(n))


def load_uid_names(c, uids) -> Dict[int, str]:
    from src.domains.mgmt import public as mgmt_public

    todo = sorted({str(u).strip() for u in uids if str(u or "").strip() not in ("", "0", "None")})
    out: Dict[int, str] = {}
    for i in range(0, len(todo), 500):
        part = todo[i:i + 500]
        try:
            rows = mgmt_public.account_name_rows_by_ids(part, cursor=c)
        except Exception:
            return out
        for uid, name in rows:
            if name:
                out[int(uid)] = name
    return out


def build_wip_distribution(rows, bot_names: Sequence[str] = (),
                           uid_names: Optional[Dict[int, str]] = None,
                           unassigned_label: str = UNASSIGNED_LABEL) -> Dict[str, Any]:
    uid_names = uid_names or {}
    human: Dict[str, int] = {}
    bots: Dict[str, int] = {}
    done_human: Dict[str, int] = {}
    done_bots: Dict[str, int] = {}
    unassigned = 0
    for status, _created, completed_at, created_by, assignee, uid in rows:
        name = (created_by or "").strip() or (assignee or "").strip()
        if not name and uid:
            name = (uid_names.get(int(uid)) or "").strip()
        if status in _CLOSED_STATUSES:
            if status == "completed" and parse_local_ts(completed_at) and name:
                bucket_done = done_bots if is_bot_name(name, bot_names) else done_human
                bucket_done[name] = bucket_done.get(name, 0) + 1
            continue
        if not name:
            unassigned += 1
            continue
        bucket = bots if is_bot_name(name, bot_names) else human
        bucket[name] = bucket.get(name, 0) + 1
    total = sum(human.values()) + sum(bots.values()) + unassigned
    merged = []
    for name, cnt in human.items():
        merged.append((name, cnt, done_human.get(name, 0), "human"))
    for name, cnt in bots.items():
        merged.append((name, cnt, done_bots.get(name, 0), "bot"))
    merged.sort(key=lambda x: (-(x[1] + x[2]), x[0]))
    out = []
    for name, cnt, done, kind in merged:
        out.append({"name": name, "count": cnt, "open": cnt,
                    "completed": done, "total": cnt + done, "kind": kind,
                    "share": (cnt / total) if total else 0.0})
    if unassigned:
        out.append({"name": unassigned_label, "count": unassigned,
                    "open": unassigned, "completed": 0, "total": unassigned,
                    "kind": "unassigned",
                    "share": (unassigned / total) if total else 0.0})
    human_total = sum(human.values())
    return {
        "items": out,
        "total": total,
        "human_total": human_total,
        "completed_total": sum(done_human.values()) + sum(done_bots.values()),
        "bot_total": sum(bots.values()),
        "unassigned_total": unassigned,
        "human_share": (human_total / total) if total else 0.0,
        "top2_share": (sum(v for _, v in sorted(human.items(), key=lambda kv: -kv[1])[:2]) / total) if total else 0.0,
    }



DELIVERY_GROUP_ALL = "all"


def _fetch_task_rows(c, repo_keys: Sequence[str]):
    from src.domains.runtime import public as runtime_public

    try:
        return runtime_public.efficiency_task_rows(repo_keys, cursor=c)
    except Exception:
        return []


def _task_durations_minutes(rows, statuses=None):
    out = []
    dirty = 0
    for status, started_at, completed_at, agent_type in rows:
        if statuses is not None and status not in statuses:
            continue
        st = parse_local_ts(started_at)
        en = parse_local_ts(completed_at)
        if not st or not en:
            continue
        mins = (en - st).total_seconds() / 60.0
        if mins < 0:
            dirty += 1
            continue
        out.append((status, mins, agent_type or ""))
    return out, dirty


def _delivery_slice(pairs) -> Dict[str, Any]:
    values = [m for _, m, _t in pairs]
    return {
        "p50_min": round(_percentile(values, 0.50), 2) if values else None,
        "p90_min": round(_percentile(values, 0.90), 2) if values else None,
        "p99_min": round(_percentile(values, 0.99), 2) if values else None,
        "sample": len(values),
        "buckets": _bucketize(values, DELIVERY_BUCKETS_MIN),
    }


def build_task_delivery(rows, group_by: str = DELIVERY_GROUP_ALL) -> Dict[str, Any]:
    pairs, dirty = _task_durations_minutes(rows)
    by_status: Dict[str, Any] = {}
    statuses = sorted({p[0] for p in pairs})
    for st in statuses:
        sub = [p for p in pairs if p[0] == st]
        by_status[st] = _delivery_slice(sub)

    by_agent_type: Dict[str, Any] = {}
    for at in sorted({p[2] for p in pairs if p[2]}):
        sub = [p for p in pairs if p[2] == at]
        by_agent_type[at] = _delivery_slice(sub)

    if group_by and group_by != DELIVERY_GROUP_ALL:
        sel = [p for p in pairs if p[0] == group_by]
    else:
        sel = pairs
    result = _delivery_slice(sel)
    result.update({
        "group_by": group_by or DELIVERY_GROUP_ALL,
        "sample": len(sel),
        "total_tasks": len(rows),
        "dirty_skipped": dirty,
        "by_status": by_status,
        "by_agent_type": by_agent_type,
    })
    return result



def parse_week_label(label: str) -> Optional[datetime]:
    import re as _re
    m = _re.match(r"^(?:(\d{4})-)?W(\d{1,2})$", (label or "").strip(), _re.I)
    if not m:
        return None
    year = int(m.group(1)) if m.group(1) else datetime.now().isocalendar()[0]
    week = int(m.group(2))
    if not 1 <= week <= 53:
        return None
    try:
        return datetime.fromisocalendar(year, week, 1)
    except ValueError:
        return None


def build_daily(rows, week_monday: datetime) -> Dict[str, Any]:
    created_ts: List[datetime] = []
    completed_ts: List[datetime] = []
    for status, created_at, completed_at, *_rest in rows:
        c_at = parse_local_ts(created_at)
        if c_at:
            created_ts.append(c_at)
        if status == "completed":
            d_at = parse_local_ts(completed_at)
            if d_at:
                completed_ts.append(d_at)
    created_ts.sort()
    completed_ts.sort()

    wd = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    days = []
    for i in range(7):
        start = week_monday + timedelta(days=i)
        end = start + timedelta(days=1) - timedelta(microseconds=1)
        lo = start - timedelta(microseconds=1)
        days.append({
            "date": start.strftime("%Y-%m-%d"),
            "label": start.strftime("%m-%d"),
            "weekday": wd[i],
            "created": bisect_right(created_ts, end) - bisect_right(created_ts, lo),
            "completed": bisect_right(completed_ts, end) - bisect_right(completed_ts, lo),
            "backlog": max(0, bisect_right(created_ts, end) - bisect_right(completed_ts, end)),
        })
    return {
        "week": iso_week_label(week_monday),
        "week_start": week_monday.strftime("%Y-%m-%d"),
        "days": days,
        "totals": {
            "created": sum(d["created"] for d in days),
            "completed": sum(d["completed"] for d in days),
        },
    }


CYCLE_BUCKETS = [
    ("<1天", 1.0), ("1-3天", 3.0), ("3-7天", 7.0),
    ("1-2周", 14.0), ("2-4周", 28.0), (">4周", None),
]


def _bucket_of(value: float, buckets) -> Optional[str]:
    for label, upper in buckets:
        if upper is None or value <= upper:
            return label
    return None


def _fetch_issue_detail_rows(c, repo_keys: Sequence[str]):
    from src.domains.runtime import public as runtime_public

    return runtime_public.efficiency_issue_detail_rows(repo_keys, cursor=c)


def load_scene_names(c, scene_ids) -> Dict[str, str]:
    from src.domains.mgmt import public as mgmt_public

    todo = sorted({s for s in scene_ids if s})
    out: Dict[str, str] = {}
    for i in range(0, len(todo), 500):
        part = todo[i:i + 500]
        try:
            rows = mgmt_public.scene_display_name_rows(part, cursor=c)
        except Exception:
            return out
        for sid, name in rows:
            if name and sid not in out:
                out[sid] = name
    return out


def build_issue_list(c, repo_keys: Sequence[str], kind: str, bucket: str = "",
                     threshold_days: int = 7, now: Optional[datetime] = None,
                     limit: int = 20, offset: int = 0) -> Dict[str, Any]:
    now = now or datetime.now()
    if not repo_keys:
        return {"kind": kind, "bucket": bucket, "total": 0, "items": [], "empty": True}
    rows = _fetch_issue_detail_rows(c, repo_keys)
    scene_map = load_scene_names(c, (r[4] for r in rows))

    items = []
    for num, title, status, stage, scene_id, created_at, completed_at, creator, assignee, uid in rows:
        c_at = parse_local_ts(created_at)
        if not c_at:
            continue
        d_at = parse_local_ts(completed_at)
        rec = {
            "number": num,
            "title": title or "",
            "status": status,
            "stage": stage,
            "scene": scene_map.get(scene_id, scene_id or ""),
            "created_by": creator or assignee or (str(uid) if uid else ""),
            "created_at": c_at.strftime("%Y-%m-%d %H:%M"),
        }
        if kind in ("aging", "overdue"):
            if status in _CLOSED_STATUSES:
                continue
            age_h = (now - c_at).total_seconds() / 3600.0
            if age_h < 0:
                continue
            if kind == "overdue":
                if age_h <= threshold_days * 24:
                    continue
                rec["metric"] = round(age_h / 24.0, 1)
                rec["metric_unit"] = "days"
            else:
                if bucket and _bucket_of(age_h, AGING_BUCKETS) != bucket:
                    continue
                rec["metric"] = round(age_h / 24.0, 1)
                rec["metric_unit"] = "days"
        elif kind == "cycle":
            if status != "completed" or not d_at:
                continue
            cyc_days = (d_at - c_at).total_seconds() / 86400.0
            if cyc_days < 0:
                continue
            if bucket and _bucket_of(cyc_days, CYCLE_BUCKETS) != bucket:
                continue
            rec["metric"] = round(cyc_days * 24.0, 1)
            rec["metric_unit"] = "hours"
            rec["completed_at"] = d_at.strftime("%Y-%m-%d %H:%M")
        else:
            return {"kind": kind, "bucket": bucket, "error": "unknown_kind",
                    "items": [], "total": 0}
        items.append(rec)

    items.sort(key=lambda r: (-(r.get("metric") or 0), r.get("number") or 0))
    total = len(items)
    off = max(0, int(offset or 0))
    lim = max(1, int(limit or 20))
    return {"kind": kind, "bucket": bucket, "total": total,
            "offset": off, "limit": lim,
            "items": items[off:off + lim], "empty": total == 0}



def build_board(c, repo_keys: Sequence[str], repo_label: str = "",
                weeks: int = 12, age_threshold_days: int = 7,
                now: Optional[datetime] = None,
                bot_names: Sequence[str] = (),
                delivery_group: str = DELIVERY_GROUP_ALL) -> Dict[str, Any]:
    if not repo_keys:
        return {
            "repo": repo_label,
            "empty": True,
            "message": "no_repo_selected",
            "summary": {},
            "net_flow": {},
            "throughput": {},
            "aging": {},
            "cycle_time": {},
            "wip_by_assignee": {"items": [], "total": 0},
            "task_delivery": {"sample": 0, "by_status": {}, "by_agent_type": {}},
        }
    now = now or datetime.now()
    rows = _fetch_issue_rows(c, repo_keys)
    summary = build_summary(rows, now)
    throughput = build_throughput(rows, now, weeks=weeks)
    uid_names = load_uid_names(c, (r[5] for r in rows if r[5]))
    wip = build_wip_distribution(rows, bot_names=bot_names, uid_names=uid_names)
    task_delivery = build_task_delivery(_fetch_task_rows(c, repo_keys),
                                       group_by=delivery_group)
    return {
        "repo": repo_label,
        "empty": len(rows) == 0,
        "range": {
            "week": iso_week_label(now),
            "weeks_back": weeks,
            "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "timezone": "Asia/Shanghai",
        },
        "summary": summary,
        "net_flow": build_net_flow(rows, now, throughput),
        "throughput": throughput,
        "aging": build_aging(rows, now, threshold_days=age_threshold_days),
        "cycle_time": build_cycle_time(rows),
        "wip_by_assignee": wip,
        "task_delivery": task_delivery,
        "data_quality": {
            "issue_last_sync": summary.get("last_issue_at"),
            "stale": summary.get("stale"),
            "stale_days": summary.get("stale_days"),
        },
    }
