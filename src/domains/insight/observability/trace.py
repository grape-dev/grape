
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log

STEP_LIMIT = 200
LOG_LIMIT = 50
LOG_WINDOW_SEC = 30
_TASK_RE = None


def _sha12(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "ignore")).hexdigest()[:16]


def task_trace_id(task_id: str) -> str:
    tid = str(task_id or "").strip()
    return ("tr_" + _sha12(tid)) if tid else ""


def pipeline_trace_id(repo_key: str, issue_id: str, task_id: str = "") -> str:
    rk = str(repo_key or "").strip()
    iss = str(issue_id or "").strip()
    if rk and iss:
        return "tr_" + _sha12(f"{rk}|{iss}")
    return task_trace_id(task_id)


def _dt(raw: Any) -> Optional[datetime]:
    from src.kernel.time_utils import normalize_event_time
    s = normalize_event_time(raw)
    if not s or not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(d) -> str:
    return d.isoformat() if isinstance(d, datetime) else ""



STAMP_LIMIT_DEFAULT = 200
STAMP_LIMIT_HARD_CAP = 200


def _stamp_limit(limit: Optional[int] = None) -> int:
    raw = limit
    if raw is None:
        raw = os.environ.get("OBS_TRACE_STAMP_LIMIT", "")
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = STAMP_LIMIT_DEFAULT
    if n <= 0:
        n = STAMP_LIMIT_DEFAULT
    return min(n, STAMP_LIMIT_HARD_CAP)


def stamp_missing(limit: Optional[int] = None, trigger: str = "manual",
                  op: str = "stamp_batch", raise_on_error: bool = False) -> int:
    import time as _time

    from src.domains.insight.observability import obs_trace_metrics as _tm
    from src.kernel.owner_db import owner_lock as _owner_lock
    db_lock = _owner_lock("insight")
    from src.domains.runtime import public as runtime_public
    lim = _stamp_limit(limit)
    done = 0
    try:
        _t0 = _time.monotonic()
        with db_lock:
            rows = runtime_public.trace_unstamped_tasks(lim)
        _tm.observe_lock_hold(op, _time.monotonic() - _t0)
        if not rows:
            _tm.record_stamp_rows(trigger, "ok", 0)
            return 0
        pairs = [(tid, task_trace_id(tid),
                  pipeline_trace_id(rk or "", iss or "", tid)) for tid, rk, iss in rows]
        _t1 = _time.monotonic()
        with db_lock:
            from src.kernel.domain_read import runtime_lib as _rt_lib_sm
            from src.kernel import cross_write as _xw_sm
            _sm_done = False
            _rt_sm = _rt_lib_sm(foreign_only=True)
            if _rt_sm is not None and pairs:
                _rt_sm_ok = _rt_sm
                _sm_n: dict = {}

                def _apply_sm() -> None:
                    _sm_n["n"] = _rt_sm_ok.stamp_task_traces(pairs)

                _sm_done = _xw_sm.submit_if_lib(
                    _rt_sm_ok, "runtime", "agent_tasks_stamp_traces",
                    f"agent-traces:{len(pairs)}:{pairs[0][0]}",
                    {"pairs": [[str(p[0]), p[1], p[2]] for p in pairs]}, _apply_sm, log)
                if _sm_done:
                    done = int(_sm_n.get("n") or 0)
            if not _sm_done:
                done = runtime_public.stamp_task_traces_any(pairs)
        _tm.observe_lock_hold(op, _time.monotonic() - _t1)
    except Exception as e:
        log.warning(f"obs trace stamp_missing failed: {e}")
        _tm.record_stamp_rows(trigger, "failed")
        if raise_on_error:
            raise
        return 0
    _tm.record_stamp_rows(trigger, "ok", done)
    return done



def _steps(task_id: str) -> List[Dict[str, Any]]:
    from src.domains.runtime import public as runtime_public
    out: List[Dict[str, Any]] = []
    try:
        for r in runtime_public.trace_task_steps(task_id, STEP_LIMIT):
            out.append({
                "seq": int(r.get("seq") or 0), "type": r.get("type") or "",
                "tool": r.get("tool") or "",
                "ts": r.get("created_at") or "",
                "content": (r.get("content") or "")[:400],
                "input": (r.get("input_json") or "")[:400],
                "output": (r.get("output") or "")[:400],
            })
    except Exception as e:
        log.warning(f"obs trace steps failed task={task_id}: {e}")
    return out


def _tokens_by_task(task_ids: List[str]) -> Dict[str, Dict[str, int]]:
    import time as _time
    from src.domains.insight.observability import obs_trace_metrics as _tm
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    out: Dict[str, Dict[str, int]] = {}
    if not task_ids:
        return out
    ph = ",".join("?" * len(task_ids))
    _t0 = _time.monotonic()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT task_id, COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0),"
                " COALESCE(SUM(cache_read_tokens),0), COALESCE(SUM(cache_write_tokens),0),"
                " COALESCE(SUM(reasoning_tokens),0), COUNT(*) FROM obs_llm_usage"
                f" WHERE task_id IN ({ph}) GROUP BY task_id", tuple(task_ids))
            for tid, i, o, cr, cw, rz, n in c.fetchall():
                out[str(tid)] = {"input": int(i or 0), "output": int(o or 0),
                                 "cache_read": int(cr or 0), "cache_write": int(cw or 0),
                                 "reasoning": int(rz or 0), "calls": int(n or 0),
                                 "total": int(i or 0) + int(o or 0) + int(cr or 0)
                                          + int(cw or 0) + int(rz or 0)}
    except Exception as e:
        log.warning(f"obs trace tokens failed: {e}")
    finally:
        _tm.observe_lock_hold("timeline", _time.monotonic() - _t0)
    return out


def _engine_label(runtime_id: int) -> str:
    if not runtime_id:
        return ""
    from src.domains.runtime import public as runtime_public
    try:
        row = runtime_public.trace_runtime_label(int(runtime_id))
        if not row:
            return f"#{runtime_id}"
        eng = row.get("engine") or ""
        dev = row.get("device") or ""
        return (f"{eng}@{dev}" if (eng and dev) else (eng or dev or f"#{runtime_id}"))
    except Exception as e:
        log.debug(f"obs trace engine label failed runtime={runtime_id}: {e}")
        return f"#{runtime_id}"


def _engine_uid(runtime_id: int) -> str:
    if not runtime_id:
        return ""
    try:
        from src.domains.runtime import public as runtime_public
        return runtime_public.runtime_uid_of(int(runtime_id))
    except Exception:
        return ""


def _task_item(row: Dict[str, Any], tokens: Dict[str, Dict[str, int]],
               logs: List[Dict[str, Any]], with_steps: bool) -> Dict[str, Any]:
    enq = _dt(row.get("created_at"))
    disp = _dt(row.get("started_at"))
    term = _dt(row.get("completed_at"))
    status = (row.get("status") or "").lower()
    dur = round((term - disp).total_seconds(), 1) if (term and disp) else None
    wait = round((disp - enq).total_seconds(), 1) if (disp and enq) else None
    failure = ""
    if status in ("failed", "cancelled"):
        from src.domains.runtime import public as runtime_public
        _errors = runtime_public.strip_task_diagnostics(row.get("errors") or "")
        raw = (_errors or row.get("stderr") or row.get("result_text") or "")
        failure = str(raw).strip().replace("\n", " ")[:300]
    item = {
        "id": row.get("id"), "agent_type": row.get("agent_type") or "",
        "status": row.get("status") or "", "issue_id": row.get("issue_id") or "",
        "repo_key": row.get("repo_key") or "", "runtime_id": row.get("runtime_id") or 0,
        "engine": _engine_label(int(row.get("runtime_id") or 0)),
        "engine_uid": _engine_uid(int(row.get("runtime_id") or 0)),
        "enqueue_at": _iso(enq), "dispatch_at": _iso(disp), "terminal_at": _iso(term),
        "queue_wait_s": wait, "duration_s": dur,
        "event_seq": row.get("event_seq") or 0,
        "tokens": tokens.get(str(row.get("id")), {}),
        "failure_reason": failure,
        "log_hits": [l for l in logs if str(l.get("task_id")) == str(row.get("id"))][:10],
    }
    if with_steps:
        item["steps"] = _steps(str(row.get("id")))
    return item


def resolve_tasks(trace: str) -> List[Dict[str, Any]]:
    from src.domains.runtime import public as runtime_public
    t = str(trace or "").strip()
    if not t:
        return []
    try:
        if t.startswith("t_"):
            return runtime_public.trace_tasks_for_task(t)
        return runtime_public.trace_tasks_for_trace(t)
    except Exception as e:
        log.warning(f"obs trace resolve failed trace={t}: {e}")
    return []


def timeline(user: Dict[str, Any], trace: str, with_steps: bool = True) -> Dict[str, Any]:
    from src.domains.insight.observability.overview import visible_repo_keys
    from src.domains.runtime import public as runtime_public
    from src.domains.insight.observability import obs_trace_metrics as _tm
    import time as _time
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    rows = resolve_tasks(trace)
    visible = set(visible_repo_keys(user))
    rows = [r for r in rows if (r.get("repo_key") or "") in visible]
    if not rows:
        return {"trace": trace, "kind": "unknown", "tasks": [], "events": [],
                "logs": [], "log_window": {}}

    task_ids = [str(r.get("id")) for r in rows]
    tokens = _tokens_by_task(task_ids)
    ph = ",".join("?" * len(task_ids))

    logs: List[Dict[str, Any]] = []
    _tl0 = _time.monotonic()
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT ts, level, source, task_id, repo_key, msg FROM obs_log"
                      f" WHERE task_id IN ({ph}) ORDER BY ts DESC LIMIT ?",
                      tuple(task_ids + [LOG_LIMIT]))
            cols = [d[0] for d in c.description]
            logs = [dict(zip(cols, r)) for r in c.fetchall()]
    except Exception as e:
        log.warning(f"obs trace logs failed: {e}")
    finally:
        _tm.observe_lock_hold("timeline", _time.monotonic() - _tl0)

    events: List[Dict[str, Any]] = []
    seqs = [int(r.get("event_seq") or 0) for r in rows if r.get("event_seq")]
    if seqs:
        try:
            events = runtime_public.trace_events_by_seq(seqs)
        except Exception as e:
            log.warning(f"obs trace events failed: {e}")

    first, last = rows[0], rows[-1]
    pt = first.get("pipeline_trace_id") or ""
    kind = "task" if (rows[0].get("trace_id") == trace and len(rows) <= 1) else "pipeline"
    return {
        "trace": trace,
        "kind": kind,
        "pipeline_trace_id": pt,
        "repo_key": first.get("repo_key") or "",
        "issue_id": first.get("issue_id") or "",
        "tasks": [_task_item(r, tokens, logs, with_steps) for r in rows],
        "events": events,
        "logs": logs,
        "log_window_sec": LOG_WINDOW_SEC,
        "counts": {"tasks": len(rows), "failed": sum(1 for r in rows
                                                     if (r.get("status") or "").lower() == "failed")},
    }


def pipeline_by_issue(user: Dict[str, Any], repo: str, issue_id: str) -> Dict[str, Any]:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo) if repo else ""
    return timeline(user, pipeline_trace_id(rk, issue_id))
