
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from src.kernel.config import log

TOKEN_COLS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
              "reasoning_tokens")

RANGES = {"1h": 1, "6h": 6, "24h": 24, "7d": 168, "30d": 720}

DEFAULT_RANGE = "24h"

_DETAIL_COLS: Tuple[str, ...] = ("task_id", "agent_type", "engine_id", "repo_key", "run_kind",
                                 "run_id", "created_at") + TOKEN_COLS + ("cost_usd",)

MAX_ROWS = 200

#: 明细页大小：单页一次读满即翻页取尽，取数内存与它同阶、与窗口行数无关
PAGE_ROWS = 5000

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
            if key.endswith("d"):
                hours = 24 * int(float(key[:-1]))
            elif key.endswith("h"):
                hours = int(float(key[:-1]))
            else:
                hours = int(float(key))
            hours = max(1, hours)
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

class _Agg:
    """增量汇总：token 五项、total、cost 与行数；`with_tasks` 时同时记 task_id 去重集。"""

    __slots__ = ("_tok", "_cost", "_tasks", "rows")

    def __init__(self, with_tasks: bool = False):
        self._tok: Dict[str, float] = {c[:-7]: 0.0 for c in TOKEN_COLS}
        self._cost = 0.0
        self._tasks: Optional[set] = set() if with_tasks else None
        self.rows = 0

    def add(self, row: Dict[str, Any]) -> None:
        t = tokens_of(row)
        for k in self._tok:
            self._tok[k] += t[k]
        try:
            self._cost += float(row.get("cost_usd") or 0)
        except (TypeError, ValueError):
            pass
        self.rows += 1
        if self._tasks is not None:
            self._tasks.add(row.get("task_id"))

    def out(self) -> Dict[str, Any]:
        o: Dict[str, Any] = {k: round(v, 3) for k, v in self._tok.items()}
        o["total"] = round(sum(self._tok[k] for k in ("input", "output", "cache_read", "cache_write")), 3)
        o["cost_usd"] = round(self._cost, 6)
        o["rows"] = self.rows
        return o

    def task_count(self) -> int:
        return len(self._tasks or ())

def _by(rows: List[Dict[str, Any]], key: Callable[[Dict[str, Any]], Tuple],
        fields: Tuple[str, ...]) -> List[Dict[str, Any]]:
    groups: Dict[Tuple, List[Dict[str, Any]]] = {}
    order: List[Tuple] = []
    overall = _Agg()
    try:
        for r in rows:
            if keep is not None and not keep(r):
                continue
            k = key(r)
            agg = groups.get(k)
            if agg is None:
                agg = groups[k] = _Agg(with_tasks=group_tasks)
                order.append(k)
            agg.add(r)
            overall.add(r)
    except Exception as e:
        log.warning(f"obs tokens fetch failed: {e}")
        return [], _Agg().out()
    out: List[Dict[str, Any]] = []
    for k in order:
        item = dict(zip(fields, k))
        item.update(groups[k].out())
        if group_tasks:
            item["tasks"] = groups[k].task_count()
        out.append(item)
    return out, overall.out()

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
    cols = insight_public.USAGE_DETAIL_COLS
    id_at = cols.index("id")                          # 键集游标列，按列名定位不按位置
    lo, hi = _iso(start - timedelta(days=1)), _iso(end + timedelta(days=1))
    page = max(1, int(limit))
    after = 0
    while True:
        chunk = insight_public.list_usage_detail_window(
            lo, hi, repo_keys=repo_keys or (), engine_ids=engine_ids or (),
            task_id=str(task_id) if task_id else "", limit=page, after_id=after)
        raw = [dict(zip(cols, r)) for r in chunk]
        ids = sorted({str(r.get("task_id") or "") for r in raw} - {""})
        issue_of: Dict[str, Any] = {}
        if ids:
            # 关联口径：id 与 task_id 字符串形式相等
            issue_of = {str(rid): iid for rid, iid in runtime_public.task_issue_id_rows(ids)}
        for r in raw:
            r["issue_id"] = issue_of.get(str(r.get("task_id") or ""))
            d = _dt(r.get("created_at"))
            if d is None or not (start <= d <= end):
                continue                              # 精确窗口（不受 CST/方言影响）
            if issue_id and str(r.get("issue_id") or "") != str(issue_id):
                continue
            yield r
        if len(chunk) < page:
            return
        after = int(chunk[-1][id_at])                 # 末行 id = 下一页游标


def _fetch(start: datetime, end: datetime, repo_keys: Optional[List[str]] = None,
           engine_ids: Optional[List[int]] = None,
           task_id: str = "", issue_id: str = "", limit: int = PAGE_ROWS) -> List[Dict[str, Any]]:
    """物化窗口内明细（口径见 `_iter_window`），供需要整行集合的调用方使用。"""
    try:
        return list(_iter_window(start, end, repo_keys, engine_ids, task_id, issue_id, limit))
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
        out.update({"engines": [], "total": _Agg().out()})
        return out
    engines, total = _collect(_iter_window(start, end, scope_keys, scope_ids),
                              lambda r: (int(r.get("engine_id") or 0),), ("engine_id",),
                              group_tasks=True)
    names = _engine_names([e["engine_id"] for e in engines])
    for e in engines:
        e["name"] = names.get(e["engine_id"], "")
    engines.sort(key=lambda x: x["total"], reverse=True)
    out.update({"engines": engines[:MAX_ROWS], "total": total, "rows": total["rows"]})
    return out

def task_totals(user=None, repo: str = "", range_str: str = DEFAULT_RANGE,
                global_scope: bool = False, run_kind: str = "",
                limit: int = MAX_ROWS, now: Optional[datetime] = None) -> Dict[str, Any]:
    start, end = window_of(range_str, now)
    scope_keys, scope_ids, ok = _scope(user, repo, global_scope)
    out: Dict[str, Any] = {"window": {"start": _iso(start), "end": _iso(end), "range": range_str}}
    if not ok:
        out.update({"tasks": [], "total": _Agg().out()})
        return out
    def keep(row: Dict[str, Any]) -> bool:
        return not run_kind or str(row.get("run_kind") or "task") == run_kind

    tasks, total = _collect(
        _iter_window(start, end, scope_keys, scope_ids),
        lambda r: (str(r.get("task_id") or ""), str(r.get("run_kind") or "task"),
                   str(r.get("run_id") or ""), str(r.get("issue_id") or ""),
                   str(r.get("agent_type") or ""), int(r.get("engine_id") or 0)),
        ("task_id", "run_kind", "run_id", "issue_id", "stage", "engine_id"), keep=keep)
    tasks.sort(key=lambda x: x["total"], reverse=True)
    out.update({"tasks": tasks[:max(1, int(limit))], "total": total, "rows": total["rows"]})
    return out

def stage_totals(user=None, repo: str = "", range_str: str = DEFAULT_RANGE,
                 global_scope: bool = False, issue_id: str = "",
                 now: Optional[datetime] = None) -> Dict[str, Any]:
    start, end = window_of(range_str, now)
    scope_keys, scope_ids, ok = _scope(user, repo, global_scope)
    out: Dict[str, Any] = {"window": {"start": _iso(start), "end": _iso(end), "range": range_str}}
    if not ok:
        out.update({"stages": [], "total": _Agg().out()})
        return out
    stages, total = _collect(
        _iter_window(start, end, scope_keys, scope_ids, issue_id=issue_id),
        lambda r: (str(r.get("issue_id") or ""), str(r.get("agent_type") or "")),
        ("issue_id", "stage"), group_tasks=True)
    stages.sort(key=lambda x: (x["issue_id"], x["stage"]))
    out.update({"stages": stages, "total": total, "rows": total["rows"]})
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
