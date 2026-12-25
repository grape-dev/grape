
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from typing import Any, Callable, Dict, List, Optional, Tuple

from src.kernel.config import log

TOKEN_COLS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
              "reasoning_tokens")

RANGES = {"1h": 1, "6h": 6, "24h": 24, "7d": 168, "30d": 720}

DEFAULT_RANGE = "24h"

_DETAIL_COLS: Tuple[str, ...] = ("task_id", "agent_type", "engine_id", "repo_key", "run_kind",
                                 "run_id", "created_at") + TOKEN_COLS + ("cost_usd",)

MAX_ROWS = 200

def _now() -> datetime:
    return datetime.now(timezone.utc)

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()

def _dt(raw: Any) -> Optional[datetime]:
    from src.kernel.time_utils import normalize_event_time
    s = normalize_event_time(raw)
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

def window_of(range_str: str, now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    key = str(range_str or DEFAULT_RANGE).strip().lower()
    hours = RANGES.get(key)
    if hours is None:
        try:
            hours = max(1, int(float(key.rstrip("h")))) if key.endswith("h") else int(float(key))
        except (ValueError, TypeError):
            hours = RANGES[DEFAULT_RANGE]
    end = now or _now()
    return end - timedelta(hours=hours), end

def tokens_of(row: Dict[str, Any]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for col in TOKEN_COLS:
        out[col[:-7]] = float(row.get(col) or 0)
    out["total"] = sum(out[k] for k in ("input", "output", "cache_read", "cache_write"))
    return out

def _sum_rows(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    agg: Dict[str, Any] = {c[:-7]: 0.0 for c in TOKEN_COLS}
    agg["total"] = 0.0
    cost = 0.0
    for r in rows:
        t = tokens_of(r)
        for k in list(agg):
            agg[k] += t[k]
        try:
            cost += float(r.get("cost_usd") or 0)
        except (TypeError, ValueError):
            pass
    out = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in agg.items()}
    out["cost_usd"] = round(cost, 6)
    out["rows"] = len(rows)
    return out

def _by(rows: List[Dict[str, Any]], key: Callable[[Dict[str, Any]], Tuple],
        fields: Tuple[str, ...]) -> List[Dict[str, Any]]:
    groups: Dict[Tuple, List[Dict[str, Any]]] = {}
    order: List[Tuple] = []
    for r in rows:
        k = key(r)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(r)
    out: List[Dict[str, Any]] = []
    for k in order:
        item = dict(zip(fields, k))
        item.update(_sum_rows(groups[k]))
        out.append(item)
    return out

def _scope(user: Optional[Dict[str, Any]], repo: str = "", global_scope: bool = False,
           engine_ids: Optional[List[int]] = None
           ) -> Tuple[List[str], List[int], bool]:
    if global_scope:
        return [], [], True
    if repo:
        from src.kernel.repo_key import to_repo_key
        from src.domains.insight.observability.overview import visible_repo_keys
        want = set(repo_key_candidates(to_repo_key(repo)))
        hit = sorted(want & set(visible_repo_keys(user or {})))
        if not hit:
            return [], [], False
        return hit, [], True
    keys: List[str] = []
    try:
        from src.domains.insight.observability.overview import visible_repo_keys
        keys = sorted(visible_repo_keys(user or {}))
    except Exception as e:
        log.warning(f"obs tokens scope repos failed: {e}")
    ids = [int(x) for x in (engine_ids or []) if x]
    if not keys and not ids:
        return [], [], False
    return keys, ids, True

def _fetch(start: datetime, end: datetime, repo_keys: Optional[List[str]] = None,
           engine_ids: Optional[List[int]] = None,
           task_id: str = "", issue_id: str = "", limit: int = 20000) -> List[Dict[str, Any]]:
    from src.domains.insight import public as insight_public
    from src.domains.runtime import public as runtime_public
    try:
        raw_rows = insight_public.list_usage_detail_window(
            _iso(start - timedelta(days=1)), _iso(end + timedelta(days=1)),
            repo_keys=repo_keys or (), engine_ids=engine_ids or (),
            task_id=str(task_id) if task_id else "", limit=limit)
    except Exception as e:
        log.warning(f"obs tokens fetch failed: {e}")
        return []
    raw = [dict(zip(_DETAIL_COLS, r)) for r in raw_rows]
    if not raw:
        return []
    ids: List[str] = []
    seen: set = set()
    for r in raw:
        t = str(r.get("task_id") or "")
        if t and t not in seen:
            seen.add(t)
            ids.append(t)
    try:
        pairs = runtime_public.task_issue_id_rows(ids)
    except Exception as e:
        log.warning(f"obs tokens issue map failed: {e}")
        return []
    issue_of = {str(rid): iid for rid, iid in pairs}
    for r in raw:
        r["issue_id"] = issue_of.get(str(r.get("task_id") or ""))
    out: List[Dict[str, Any]] = []
    for r in raw:
        d = _dt(r.get("created_at"))
        if d is None or not (start <= d <= end):
            continue
        if issue_id and str(r.get("issue_id") or "") != str(issue_id):
            continue
        out.append(r)
    return out

def engine_totals(user=None, repo: str = "", range_str: str = DEFAULT_RANGE,
                  global_scope: bool = False, engine_ids: Optional[List[int]] = None,
                  now: Optional[datetime] = None) -> Dict[str, Any]:
    start, end = window_of(range_str, now)
    scope_keys, scope_ids, ok = _scope(user, repo, global_scope, engine_ids)
    out: Dict[str, Any] = {"window": {"start": _iso(start), "end": _iso(end), "range": range_str}}
    if not ok:
        out.update({"engines": [], "total": _sum_rows([])})
        return out
    rows = _fetch(start, end, scope_keys, scope_ids)
    engines = _by(rows, lambda r: (int(r.get("engine_id") or 0),), ("engine_id",))
    for e in engines:
        e["tasks"] = len({r.get("task_id") for r in rows
                          if int(r.get("engine_id") or 0) == e["engine_id"]})
    names = _engine_names([e["engine_id"] for e in engines])
    for e in engines:
        e["name"] = names.get(e["engine_id"], "")
    engines.sort(key=lambda x: x["total"], reverse=True)
    out.update({"engines": engines[:MAX_ROWS], "total": _sum_rows(rows), "rows": len(rows)})
    return out

def task_totals(user=None, repo: str = "", range_str: str = DEFAULT_RANGE,
                global_scope: bool = False, run_kind: str = "",
                limit: int = MAX_ROWS, now: Optional[datetime] = None) -> Dict[str, Any]:
    start, end = window_of(range_str, now)
    scope_keys, scope_ids, ok = _scope(user, repo, global_scope)
    out: Dict[str, Any] = {"window": {"start": _iso(start), "end": _iso(end), "range": range_str}}
    if not ok:
        out.update({"tasks": [], "total": _sum_rows([])})
        return out
    rows = _fetch(start, end, scope_keys, scope_ids)
    if run_kind:
        rows = [r for r in rows if str(r.get("run_kind") or "task") == run_kind]
    tasks = _by(rows, lambda r: (str(r.get("task_id") or ""), str(r.get("run_kind") or "task"),
                                 str(r.get("run_id") or ""), str(r.get("issue_id") or ""),
                                 str(r.get("agent_type") or ""), int(r.get("engine_id") or 0)),
                ("task_id", "run_kind", "run_id", "issue_id", "stage", "engine_id"))
    tasks.sort(key=lambda x: x["total"], reverse=True)
    out.update({"tasks": tasks[:max(1, int(limit))], "total": _sum_rows(rows), "rows": len(rows)})
    return out

def stage_totals(user=None, repo: str = "", range_str: str = DEFAULT_RANGE,
                 global_scope: bool = False, issue_id: str = "",
                 now: Optional[datetime] = None) -> Dict[str, Any]:
    start, end = window_of(range_str, now)
    scope_keys, scope_ids, ok = _scope(user, repo, global_scope)
    out: Dict[str, Any] = {"window": {"start": _iso(start), "end": _iso(end), "range": range_str}}
    if not ok:
        out.update({"stages": [], "total": _sum_rows([])})
        return out
    rows = _fetch(start, end, scope_keys, scope_ids, issue_id=issue_id)
    stages = _by(rows, lambda r: (str(r.get("issue_id") or ""), str(r.get("agent_type") or "")),
                 ("issue_id", "stage"))
    for s in stages:
        s["tasks"] = len({r.get("task_id") for r in rows
                          if str(r.get("issue_id") or "") == s["issue_id"]
                          and str(r.get("agent_type") or "") == s["stage"]})
    stages.sort(key=lambda x: (x["issue_id"], x["stage"]))
    out.update({"stages": stages, "total": _sum_rows(rows), "rows": len(rows)})
    return out

def issue_stages(issue_id: str, user=None, repo: str = "", range_str: str = "30d",
                 global_scope: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    data = stage_totals(user=user, repo=repo, range_str=range_str, global_scope=global_scope,
                        issue_id=issue_id, now=now)
    tasks = task_totals(user=user, repo=repo, range_str=range_str, global_scope=global_scope,
                        now=now).get("tasks", [])
    data["tasks"] = [t for t in tasks if str(t.get("issue_id") or "") == str(issue_id)]
    data["issue_id"] = str(issue_id)
    return data

def summary(user=None, repo: str = "", range_str: str = DEFAULT_RANGE,
            global_scope: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    e = engine_totals(user=user, repo=repo, range_str=range_str, global_scope=global_scope, now=now)
    t = task_totals(user=user, repo=repo, range_str=range_str, global_scope=global_scope, now=now)
    s = stage_totals(user=user, repo=repo, range_str=range_str, global_scope=global_scope, now=now)
    return {"engines": e["total"]["total"], "tasks": t["total"]["total"],
            "stages": s["total"]["total"], "rows": e.get("rows", 0),
            "equal": e["total"]["total"] == t["total"]["total"] == s["total"]["total"]}

def _engine_names(ids: List[int]) -> Dict[int, str]:
    ids = sorted({int(i) for i in ids if i})
    if not ids:
        return {}
    from src.domains.runtime import public as runtime_public
    out: Dict[int, str] = {}
    try:
        for rid, nm in runtime_public.runtime_credential_display_names(ids):
            out[int(rid)] = str(nm or "")
    except Exception as e:
        log.warning(f"obs tokens engine names failed: {e}")
    return out

from src.kernel.repo_key import repo_key_candidates
