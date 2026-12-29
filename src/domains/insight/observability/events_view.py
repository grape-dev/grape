
from __future__ import annotations

from datetime import datetime, timezone

from typing import Any, Dict, List, Optional, Set

from src.kernel.time_utils import normalize_event_time

from src.kernel.config import log

from src.domains.runtime.agents.failure_info import classify_root_cause, parse_failure_info
from src.kernel.workspace_errors import is_capacity_error_code as _is_capacity_error_code

L1_SOURCES = ("monitor", "gap", "mutation", "slo", "task", "change")

L2_SOURCES = L1_SOURCES + ("audit",)

_NEXT_STEP = {
    "runtime_silent": "device",
    "repo_silent": "timeline",
    "task_stuck": "timeline",
    "task_failed": "timeline",
    "task_failure_rate": "timeline",
    "task_success_rate_drop": "timeline",
    "task_queue_backlog": "logs",
    "slo_breached": "logs",
    "change": "issue",
}

Q_MAX = 64

_CHANGE_REPO_KEY_CHUNK = 200

def norm_q(q: Any) -> str:
    return str(q or "").strip()[:Q_MAX]

def _like(v: str) -> str:
    return f"%{v}%"

STATES = ("firing", "resolved", "stuck", "failed", "done", "cancelled", "completed")

_STATE_ALIAS = {"firing": ("firing", "stuck"), "resolved": ("resolved", "failed")}

_POINT_SOURCES = ("change", "audit")

_OUTCOME = {"task_failed": "failed", "task_stuck": "stuck", "change": "merged"}

_NEXT_STEP_EXTRA = {"timeline": ("logs",), "logs": ("timeline",), "issue": ("timeline",),
                    "device": ("logs",), "": ()}

def _now() -> datetime:
    return datetime.now(timezone.utc)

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

def _dur(started: Optional[datetime], ended: Optional[datetime], now: datetime) -> tuple:
    if not started:
        return 0, False
    if ended:
        return max(0, int((ended - started).total_seconds())), False
    return max(0, int((now - started).total_seconds())), True

def _device_id(dim_key: Any) -> str:
    dk = str(dim_key or "")
    return dk.split(":", 1)[1] if dk.startswith("runtime:") else ""

def _state_ok(item: Dict[str, Any], state: str) -> bool:
    if not state:
        return True
    return str(item.get("state") or "") in _STATE_ALIAS.get(state, (state,))

def _finalize(item: Dict[str, Any]) -> Dict[str, Any]:
    src = str(item.get("source") or "")
    st = str(item.get("state") or "")
    device_id = _device_id(item.get("dim_key"))
    end = ""
    if not item.get("ongoing") and src not in _POINT_SOURCES:
        end = str(item.get("last_seen_at") or "")
    primary = str(item.get("next_step") or "")
    steps: List[str] = []
    for _s in [primary] + list(_NEXT_STEP_EXTRA.get(primary, ())):
        if _s and _s not in steps:
            steps.append(_s)
    if not device_id:
        steps = [s for s in steps if s != "device"]
    if not item.get("task_id") and src != "task":
        steps = [s for s in steps if s != "timeline"]
    if not item.get("issue_id"):
        steps = [s for s in steps if s != "issue"]
    if not steps and src != "audit":
        steps = ["logs"]
    item["ts_kind"] = "point" if src in _POINT_SOURCES else "interval"
    item["outcome"] = (_OUTCOME.get(str(item.get("kind") or ""), "")
                       if src in ("task", "change") else "")
    item["state_label_key"] = f"observability.state.{st}" if st in STATES else ""
    item["ended_at"] = end
    item["target"] = {"repo_key": item.get("repo_key") or "",
                      "issue_id": str(item.get("issue_id") or ""),
                      "device_id": device_id}
    item["next_step"] = steps
    return item

def parse_cursor(raw: Any) -> Optional[tuple]:
    s = str(raw or "").strip()
    if not s:
        return None
    ts, _, key = s.partition("|")
    return (ts.strip(), key.strip()) if ts.strip() else None

def _alert_events(user: Dict[str, Any], state: str, repo: str, limit: int,
                  global_scope: bool = False, q: str = "") -> List[Dict[str, Any]]:
    from src.domains.insight.observability import alerts as al
    status = {"firing": "firing", "resolved": "resolved"}.get(state, "")
    try:
        rows = (al.list_events_all(status=status, limit=limit, repo=repo, q=q) if global_scope
                else al.list_events(user, status=status, limit=limit, repo=repo, q=q))
    except Exception as e:
        log.warning(f"obs events: alert source failed: {e}")
        return []
    now = _now()
    out: List[Dict[str, Any]] = []
    for r in rows:
        src = str(r.get("source") or "monitor")
        if src not in ("monitor", "gap", "mutation", "slo"):
            src = "monitor"
        started = _dt(r.get("first_fired_at"))
        ended = _dt(r.get("resolved_at")) if (r.get("status") == "resolved") else None
        dur, ongoing = _dur(started, ended, now)
        out.append({
            "key": f"alert:{r.get('id')}", "source": src, "kind": str(r.get("rule_name") or ""),
            "level": str(r.get("severity") or "warning"),
            "scope": str(r.get("level") or "user"),
            "repo_key": r.get("repo_key") or "", "dim_key": r.get("dim_key") or "",
            "issue_id": "", "task_id": str(r.get("link_task_id") or ""), "trace_id": "",
            "started_at": normalize_event_time(r.get("first_fired_at")) or "",
            "last_seen_at": normalize_event_time(r.get("last_seen_at")) or "",
            "duration_sec": dur, "ongoing": ongoing,
            "state": str(r.get("status") or ""),
            "value": r.get("value"), "threshold": r.get("threshold"),
            "metric": str(r.get("metric") or ""),
            "silenced": bool(r.get("silenced_until")),
            "escalated": bool((r.get("escalated_at") or "").strip()),
            "next_step": _NEXT_STEP.get(str(r.get("rule_name") or ""), "logs"),
        })
    return out

def _err_text(e: Any) -> str:
    if isinstance(e, dict):
        for k in ("localized_message", "message", "error_code"):
            if e.get(k):
                return str(e.get(k))
        return str(next(iter(e.values()), ""))
    return str(e or "")


def _task_failed_detail(errs, result_text, failure_info) -> str:
    info = parse_failure_info(failure_info)
    err0 = errs[0] if errs else None
    code = str(err0.get("error_code") or "") if isinstance(err0, dict) else ""
    code = code or str(info.get("error_code") or "")
    etype = str(info.get("error_type") or "")
    base = _err_text(err0) if errs else str(result_text or "")
    capacity = _is_capacity_error_code(code)
    prefix = []
    if capacity and code and f"error_code={code}" not in base:
        prefix.append(f"error_code={code}")
    if etype and (capacity or etype == "WorkspaceSetupError") \
            and f"error_type={etype}" not in base:
        prefix.append(f"error_type={etype}")
    return ((" ".join(prefix) + " | ") if prefix else "") + base


def _task_hay(item: Dict[str, Any]) -> str:
    parts = [str(item.get(k) or "") for k in
             ("kind", "repo_key", "issue_id", "task_id", "state", "detail", "title")]
    errs = item.get("errors")
    if isinstance(errs, list):
        parts.extend(str(e) for e in errs)
    return " ".join(parts).lower()

def _task_events(user: Dict[str, Any], state: str, repo: str, limit: int,
                 repo_keys: Optional[Set[str]] = None, global_scope: bool = False,
                 q: str = ""
                 ) -> List[Dict[str, Any]]:
    from src.domains.insight.routes.dashboard import get_ops_overview
    try:
        ops = get_ops_overview(repo=repo, user=user) or {}
    except Exception as e:
        log.warning(f"obs events: task source failed: {e}")
        return []
    tasks = (ops.get("tasks") or {})
    now = _now()
    out: List[Dict[str, Any]] = []
    if state in ("", "firing", "stuck"):
        for t in (tasks.get("stuck_tasks") or []):
            started = _dt(t.get("started_at"))
            dur, ongoing = _dur(started, None, now)
            out.append({
                "key": f"task:{t.get('id')}:stuck", "source": "task", "kind": "task_stuck",
                "level": "warning", "repo_key": t.get("repo_key") or "", "dim_key": "",
                "issue_id": str(t.get("issue_id") or ""), "task_id": str(t.get("id") or ""),
                "trace_id": "", "started_at": normalize_event_time(t.get("started_at")) or "",
                "last_seen_at": "", "duration_sec": dur, "ongoing": ongoing,
                "state": "stuck", "value": None, "threshold": None, "metric": "",
                "silenced": False, "escalated": False, "next_step": "timeline",
            })
    if state in ("", "resolved", "failed"):
        for t in (tasks.get("failed_tasks") or [])[:limit]:
            started = _dt(t.get("started_at"))
            ended = _dt(t.get("completed_at"))
            dur, ongoing = _dur(started, ended, now)
            errs = t.get("errors") or []
            out.append({
                "key": f"task:{t.get('id')}:failed", "source": "task", "kind": "task_failed",
                "level": "warning", "repo_key": t.get("repo_key") or "", "dim_key": "",
                "issue_id": str(t.get("issue_id") or ""), "task_id": str(t.get("id") or ""),
                "trace_id": "", "started_at": normalize_event_time(t.get("started_at")) or "",
                "last_seen_at": normalize_event_time(t.get("completed_at")) or "",
                "duration_sec": dur, "ongoing": ongoing, "state": "failed",
                "value": None, "threshold": None, "metric": "",
                "detail": _task_failed_detail(
                    errs, t.get("result_text") or "", t.get("failure_info") or {})[:200],
                "exit_code": t.get("exit_code"),
                "root_cause": classify_root_cause(t.get("failure_info") or {}),
                "silenced": False, "escalated": False, "next_step": "timeline",
            })
    if q:
        ql = q.lower()
        out = [x for x in out if ql in _task_hay(x)]
    return out

def _source_meta(items: List[Dict[str, Any]], as_of: datetime,
                 sources: Optional[List[str]] = None,
                 extras: Optional[Dict[str, Dict[str, Any]]] = None
                 ) -> Dict[str, Dict[str, Any]]:
    """源级新鲜度/覆盖元数据（Issue #7548）。**只描述本次取数窗口**，不是全量口径：
    `max_last_seen_at` 优先 `last_seen_at`、其次 `started_at`；`lag_sec` 相对 `as_of`；
    `covered_repos` 为窗口内实际出现事件的仓库键；`coverage_basis` 固定为取数窗口。
    `sources` 中的每个源都会产出条目（窗口内无事件时为空覆盖/空滞后），消费方据此
    区分「无新事件」与「滞后/未覆盖」；条目在游标过滤前计算，翻页时保持稳定。
    `extras` 按源附加结构化缺口字段（如 task 源的 `dropped_unregistered`/`dropped_repos`）。"""
    per: Dict[str, List[Dict[str, Any]]] = {str(s): [] for s in (sources or [])}
    for x in items:
        per.setdefault(str(x.get("source") or ""), []).append(x)
    meta: Dict[str, Dict[str, Any]] = {}
    for src, rows in per.items():
        best: Optional[datetime] = None
        repos: Set[str] = set()
        for x in rows:
            d = _dt(x.get("last_seen_at") or x.get("started_at") or "")
            if d and (best is None or d > best):
                best = d
            rk = str(x.get("repo_key") or "")
            if rk:
                repos.add(rk)
        entry: Dict[str, Any] = {
            "max_last_seen_at": normalize_event_time(best.isoformat()) if best else "",
            "lag_sec": max(0, int((as_of - best).total_seconds())) if best else None,
            "covered_repos": sorted(repos),
            "covered_repo_count": len(repos),
            "coverage_basis": "fetch_window",
        }
        if extras and src in extras:
            entry.update(extras[src])
        meta[src] = entry
    return meta


def _change_events(user: Dict[str, Any], state: str, repo: str, limit: int,
                   repo_keys: Set[str], all_repos: bool = False, q: str = "") -> List[Dict[str, Any]]:
    if not all_repos and not repo_keys:
        return []
    _COLS = ("seq, repo_key, event_type, issue_id, title, actor, duration, started_at,"
             " completed_at, created_at, entity_type")
    keys: List[str] = [] if all_repos else sorted(repo_keys)

    def _sql_for(part: List[str]) -> tuple[str, tuple]:
        _sql = "event_type='pull_request_merged'"
        _p: List[Any] = []
        if part:
            _sql += f" AND repo_key IN ({','.join('?' * len(part))})"
            _p.extend(part)
        if q:
            _sql += " AND (title LIKE ? OR actor LIKE ? OR issue_id LIKE ?)"
            _p.extend([_like(q)] * 3)
        return _sql, tuple(_p)

    rows: List[tuple] = []
    try:
        from src.domains.runtime import public as _runtime_public
        if len(keys) > _CHANGE_REPO_KEY_CHUNK:
            for i in range(0, len(keys), _CHANGE_REPO_KEY_CHUNK):
                _sql, _p = _sql_for(keys[i:i + _CHANGE_REPO_KEY_CHUNK])
                rows.extend(_runtime_public.query_events_any(_COLS, _sql, _p, "seq DESC"))
            rows.sort(key=lambda r: int(r[0]), reverse=True)
            rows = rows[:int(limit)]
        else:
            _sql, _p = _sql_for(keys)
            rows = _runtime_public.query_events_any(_COLS, _sql, _p, "seq DESC", int(limit))
    except Exception as e:
        log.warning(f"obs events: change source failed: {e}")
        return []
    now = _now()
    out: List[Dict[str, Any]] = []
    for seq, repo_key, _etype, issue_id, title, actor, duration, started_at, completed_at, \
            created_at, _entity in rows:
        started = _dt(started_at) or _dt(created_at)
        ended = _dt(completed_at)
        dur, ongoing = _dur(started, ended, now)
        try:
            if not ended and duration:
                dur, ongoing = int(float(duration)), False
        except Exception:
            pass
        out.append({
            "key": f"change:{seq}", "source": "change", "kind": "change",
            "level": "info", "repo_key": repo_key or "", "dim_key": "",
            "issue_id": str(issue_id or ""), "task_id": "", "trace_id": "",
            "started_at": normalize_event_time(started_at or created_at) or "",
            "last_seen_at": normalize_event_time(completed_at) or "",
            "duration_sec": dur, "ongoing": ongoing, "state": "done",
            "title": title or "", "actor": actor or "", "value": None, "threshold": None,
            "metric": "", "silenced": False, "escalated": False, "next_step": "issue",
        })
    return out

def _audit_events(state: str, limit: int, q: str = "") -> List[Dict[str, Any]]:
    from src.domains.mgmt import public as _mgmt_public
    rows: List[tuple] = []
    try:
        rows = _mgmt_public.audit_recent_rows(int(limit), _like(q) if q else "")
    except Exception as e:
        log.warning(f"obs events: audit source failed: {e}")
        return []
    out: List[Dict[str, Any]] = []
    for aid, etype, user_id, operator_id, ip, created_at, detail in rows:
        out.append({
            "key": f"audit:{aid}", "source": "audit", "kind": str(etype or ""),
            "level": "info", "repo_key": "", "dim_key": "",
            "issue_id": "", "task_id": "", "trace_id": "",
            "started_at": normalize_event_time(created_at) or "", "last_seen_at": "",
            "duration_sec": 0, "ongoing": False, "state": "done",
            "title": str(etype or ""), "actor": str(operator_id or user_id or ""),
            "ip": ip or "", "detail": str(detail or "")[:200],
            "value": None, "threshold": None, "metric": "",
            "silenced": False, "escalated": False, "next_step": "",
        })
    return out

def unified_events(user: Dict[str, Any], sources: Optional[List[str]] = None, state: str = "",
                   repo: str = "", limit: int = 100, allow_audit: bool = False,
                   global_scope: bool = False, q: Any = "", before: Any = "") -> Dict[str, Any]:
    from src.domains.insight.observability.overview import visible_repo_keys
    allow = L2_SOURCES if allow_audit else L1_SOURCES
    want = [s for s in (sources or allow) if s in allow]
    if not want:
        want = list(allow)
    repo_keys: Set[str] = set()
    if not global_scope:
        try:
            repo_keys = set(visible_repo_keys(user))
        except Exception as e:
            log.warning(f"obs events: visible keys failed: {e}")
        if repo:
            from src.kernel.repo_key import to_repo_key
            want_keys = set(repo_key_candidates(to_repo_key(repo)))
            hit = sorted(want_keys & repo_keys)
            if not hit:
                from src.domains.insight.observability.overview import RepoNotVisible
                raise RepoNotVisible(repo)
            repo_keys = set(hit)

    kw = norm_q(q)
    n_limit = max(1, min(int(limit or 100), 1000))
    fetch_n = min(1000, max(n_limit * 3, n_limit + 1))
    as_of = _now()
    items: List[Dict[str, Any]] = []
    if any(s in want for s in ("monitor", "gap", "mutation", "slo")):
        items.extend(_alert_events(user, state, repo, fetch_n, global_scope=global_scope, q=kw))
    task_dropped_unregistered = 0
    task_dropped_repos: List[Dict[str, str]] = []
    if "task" in want:
        got = _task_events(user, state, repo, fetch_n, q=kw)
        if not global_scope:
            kept: List[Dict[str, Any]] = []
            dropped_repo_keys: Set[str] = set()
            for x in got:
                rk = str(x.get("repo_key") or "")
                if rk in repo_keys:
                    kept.append(x)
                else:
                    task_dropped_unregistered += 1
                    if rk:
                        dropped_repo_keys.add(rk)
            task_dropped_repos = [{"source": "task", "repo_key": rk}
                                  for rk in sorted(dropped_repo_keys)]
            got = kept
        items.extend(got)
    if "change" in want:
        items.extend(_change_events(user, state, repo, fetch_n, repo_keys,
                                    all_repos=global_scope, q=kw))
    if "audit" in want and allow_audit:
        items.extend(_audit_events(state, fetch_n, q=kw))

    items = [x for x in items if x["source"] in want and _state_ok(x, state)]
    items = [_finalize(x) for x in items]
    source_meta = _source_meta(items, as_of, sources=want, extras={
        "task": {"dropped_unregistered": task_dropped_unregistered,
                 "dropped_repos": task_dropped_repos},
    })
    cur = parse_cursor(before)
    if cur:
        items = [x for x in items
                 if (str(x.get("started_at") or ""), str(x.get("key") or "")) < cur]
    window_counts: Dict[str, int] = {}
    for x in items:
        window_counts[x["source"]] = window_counts.get(x["source"], 0) + 1
    items.sort(key=lambda x: (x.get("started_at") or "", x.get("key") or ""), reverse=True)
    page = items[:n_limit]
    counts: Dict[str, int] = {}
    for x in page:
        counts[x["source"]] = counts.get(x["source"], 0) + 1
    truncated = sorted(s for s, n in window_counts.items() if n >= fetch_n)
    next_cursor = None
    if len(items) > n_limit and page:
        next_cursor = f"{page[-1].get('started_at') or ''}|{page[-1].get('key') or ''}"
    return {"events": page, "total": len(page), "next_cursor": next_cursor,
            "truncated_sources": truncated,
            "by_source": counts, "q": kw, "state": str(state or ""),
            "sources": list(want), "global": bool(allow_audit),
            "scope": {"kind": "global" if global_scope else "visible_repos",
                      "visible_repo_count": None if global_scope else len(repo_keys),
                      "narrowed_by_repo": bool(repo)},
            "as_of": normalize_event_time(as_of.isoformat()),
            "source_meta": source_meta}

from src.kernel.repo_key import repo_key_candidates
