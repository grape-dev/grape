
from __future__ import annotations

import hashlib

import logging

import re

from datetime import datetime, timedelta, timezone

from decimal import Decimal

from typing import Any, Dict, Iterable, List, Optional, Sequence

log = logging.getLogger("observability.llm_usage")

_TOKEN_FIELDS: Dict[str, Sequence[str]] = {
    "input_tokens": ("input_tokens", "input", "prompt_tokens", "prompt", "inputTokens"),
    "output_tokens": ("output_tokens", "output", "completion_tokens", "completion", "outputTokens"),
    "cache_read_tokens": ("cache_read_tokens", "cache_read", "cache_read_input_tokens", "cachedReadTokens"),
    "cache_write_tokens": ("cache_write_tokens", "cache_write", "cache_creation_input_tokens", "cachedWriteTokens"),
    "reasoning_tokens": ("reasoning_tokens", "reasoning", "reasoning_output_tokens", "thoughtTokens"),
}

_MODEL_SEP_RE = re.compile(r"[\s_]+")

MODEL_UNKNOWN = "unknown"

def _to_int(v: Any) -> int:
    if isinstance(v, bool) or v is None:
        return 0
    if isinstance(v, (int, float)):
        return int(v) if v > 0 else 0
    if isinstance(v, str):
        try:
            n = int(float(v))
        except (TypeError, ValueError):
            return 0
        return n if n > 0 else 0
    return 0

def normalize_tokens(raw: Dict[str, Any]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for col, aliases in _TOKEN_FIELDS.items():
        for a in aliases:
            got = _to_int(raw.get(a))
            if got:
                out[col] = got
                break
        out.setdefault(col, 0)
    return out

def normalize_model(name: str) -> str:
    s = (name or "").strip().lower()
    if "/" in s:
        s = s.split("/")[-1]
    s = _MODEL_SEP_RE.sub("-", s)
    return s.strip("-")

def normalize_provider(name: str) -> str:
    return (name or "").strip().lower()

def effective_model(m_key: Any, m_raw: Any = "") -> str:
    m = str(m_key or "").strip()
    if not m or m.lower() == MODEL_UNKNOWN:
        m = str(m_raw or "").strip()
    return m or MODEL_UNKNOWN

def stable_seq(source: str, model_key: str, turn: int = 0) -> int:
    raw = f"{source}|{model_key}|{turn}".encode("utf-8")
    return int(hashlib.sha1(raw).hexdigest()[:8], 16) & 0x7FFFFFFF

def _attribution(task_id: str) -> Dict[str, Any]:
    try:
        from src.domains.runtime import public as runtime_public
        row = runtime_public.task_attribution_row_any(task_id)
    except Exception as e:
        log.warning(f"llm_usage attribution lookup failed task={task_id}: {e}")
        return {}
    if not row:
        return {}
    repo_key, agent_type, runtime_id, user_id, issue_id = row
    return {
        "repo_key": repo_key or "",
        "agent_type": agent_type or "",
        "engine_id": int(runtime_id or 0),
        "user_id": str(user_id or 0),
        "scene_id": _scene_of(repo_key or "", issue_id or ""),
    }

def _scene_of(repo_key: str, issue_id: str) -> str:
    if not repo_key or not issue_id:
        return ""
    try:
        from src.api.session_store import get_issue_scene
        got = get_issue_scene(repo_key, issue_id)
        if got and got[0]:
            return got[0]
    except Exception:
        pass
    return ""

_INSERT_SQL = (
    "INSERT INTO obs_llm_usage ("
    "dedup_key, task_id, seq, turn, source, repo_key, scene_id, agent_type, engine_id, user_id,"
    " provider_raw, model_raw, model_key, run_id, run_kind,"
    " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens,"
    " cost_usd, cost_status, updated_at"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))"
    " ON CONFLICT(dedup_key) DO UPDATE SET "
    "task_id=excluded.task_id, seq=excluded.seq, turn=excluded.turn, source=excluded.source,"
    " provider_raw=excluded.provider_raw, model_raw=excluded.model_raw, model_key=excluded.model_key,"
    " input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens,"
    " cache_read_tokens=excluded.cache_read_tokens, cache_write_tokens=excluded.cache_write_tokens,"
    " reasoning_tokens=excluded.reasoning_tokens,"
    " cost_usd=excluded.cost_usd, cost_status=excluded.cost_status,"
    " updated_at=datetime('now')"
)

RUN_KINDS = ("task", "chat", "devops", "im", "wiki")

def dedup_key_for(run_kind: str, task_id: str, run_id: str, seq: int) -> str:
    if (run_kind or "task") == "task":
        return f"{task_id}:{seq}"
    return f"{run_kind}:{run_id}:{seq}"

ARCHIVE_KEEP_DAYS = 365

def archive_old_usage(keep_days: int = ARCHIVE_KEEP_DAYS, batch: int = 2000) -> Dict[str, int]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    out = {"archived": 0, "checked": 0}
    try:
        now = datetime.now(timezone.utc)
        cut = now - timedelta(days=keep_days)
        cut_iso = cut.isoformat()
        try:
            from src.kernel.time_utils import normalize_event_time as _nzt
        except Exception:
            _nzt = None
        cut_local = (cut + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
        with db_lock:
            c = db.cursor()
            live_cols = [r[1] for r in c.execute("PRAGMA table_info(obs_llm_usage)").fetchall()]
            arc_cols = [r[1] for r in c.execute("PRAGMA table_info(obs_llm_usage_archive)").fetchall()]
            cols = [x for x in live_cols if x in arc_cols and x != "id"]
            if not cols:
                log.warning("llm_usage archive: no shared columns, skip")
                return out
            c.execute("SELECT id, created_at FROM obs_llm_usage"
                      " WHERE created_at IS NOT NULL AND created_at != ''"
                      "   AND (created_at < ? OR created_at < ?)"
                      " ORDER BY created_at ASC LIMIT ?",
                      (cut_iso, cut_local, int(batch)))
            rows = c.fetchall()
            out["checked"] = len(rows)
            ids: List[int] = []
            for rid, ts in rows:
                _t = str(ts)
                if _nzt is not None:
                    try:
                        _n = _nzt(_t)
                        if isinstance(_n, str) and _n:
                            _t = _n
                    except Exception:
                        pass
                if _t < cut_iso:
                    ids.append(int(rid))
            if not ids:
                return out
            ph = ",".join("?" * len(ids))
            collist = ", ".join(cols)
            c.execute(f"INSERT INTO obs_llm_usage_archive ({collist})"
                      f" SELECT {collist} FROM obs_llm_usage WHERE id IN ({ph})", tuple(ids))
            moved = int(c.rowcount or 0)
            c.execute(f"DELETE FROM obs_llm_usage WHERE id IN ({ph})", tuple(ids))
            db.commit()
            out["archived"] = moved
            if moved:
                log.info(f"llm_usage archive: moved {moved} rows older than {keep_days}d")
    except Exception as e:
        log.warning(f"llm_usage archive failed: {e}")
    return out

def record_usage(task_id: str, usages: Iterable[Dict[str, Any]], source: str = "report",
                 run_kind: str = "task", run_id: str = "",
                 attr: Optional[Dict[str, Any]] = None) -> int:
    kind = (run_kind or "task").strip() or "task"
    subject = task_id if kind == "task" else (run_id or task_id)
    items: List[Dict[str, Any]] = [u for u in (usages or []) if isinstance(u, dict)]
    if not subject or not items:
        return 0
    if kind == "task" and not task_id:
        return 0
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
    except Exception as e:
        log.warning(f"llm_usage: session_manager unavailable: {e}")
        return 0

    written = 0
    try:
        _given = dict(attr or {})
        if kind == "task":
            attr = _attribution(task_id)
            for _k, _v in _given.items():
                if not attr.get(_k) and _v:
                    attr[_k] = _v
        else:
            attr = _given
        with db_lock:
            c = db.cursor()
            for u in items:
                model_raw = str(u.get("model") or u.get("model_raw") or "")
                model_key = normalize_model(model_raw) or MODEL_UNKNOWN
                turn = _to_int(u.get("turn"))
                seq = stable_seq(source, model_key, turn)
                tok = normalize_tokens(u)
                if not any(tok.values()):
                    continue
                cost = u.get("cost_usd", u.get("cost"))
                try:
                    cost = float(cost) if cost is not None else None
                except (TypeError, ValueError):
                    cost = None
                c.execute(_INSERT_SQL, (
                    dedup_key_for(kind, task_id, subject, seq),
                    task_id if kind == "task" else "",
                    seq, turn, source,
                    attr.get("repo_key", ""), attr.get("scene_id", ""),
                    attr.get("agent_type", ""), attr.get("engine_id", 0), attr.get("user_id", 0),
                    normalize_provider(u.get("provider") or u.get("provider_raw") or ""),
                    model_raw, model_key, subject, kind,
                    tok["input_tokens"], tok["output_tokens"],
                    tok["cache_read_tokens"], tok["cache_write_tokens"],
                    tok["reasoning_tokens"],
                    cost, str(u.get("cost_status") or ""),
                ))
                written += 1
            db.commit()
    except Exception as e:
        log.warning(f"llm_usage: record failed task={task_id}: {e}")
        try:
            with db_lock:
                db.rollback()
        except Exception:
            pass
        return 0
    log.info(f"llm_usage: run_kind={kind} subject={subject} source={source} rows={written}")
    return written

_BROKER_INSERT_SQL = (
    "INSERT INTO obs_llm_usage ("
    "dedup_key, task_id, seq, turn, source, repo_key, scene_id, agent_type, engine_id, user_id,"
    " run_id, run_kind, domain, status, upstream_ms, stream_bytes, client_aborted, updated_at"
    ") VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, 'task', ?, ?, ?, ?, ?, datetime('now'))"
    " ON CONFLICT(dedup_key) DO UPDATE SET "
    "domain=excluded.domain, status=excluded.status, upstream_ms=excluded.upstream_ms,"
    " stream_bytes=excluded.stream_bytes, client_aborted=excluded.client_aborted,"
    " repo_key=excluded.repo_key, scene_id=excluded.scene_id, agent_type=excluded.agent_type,"
    " engine_id=excluded.engine_id, user_id=excluded.user_id,"
    " updated_at=datetime('now')"
)

BROKER_SOURCE = "llm_broker"


def record_broker_usage(task_id: str, events) -> int:
    items = [e for e in (events or []) if isinstance(e, dict)]
    if not task_id or not items:
        return 0
    attr = _attribution(task_id)
    written = 0
    try:
        from src.kernel.owner_db import db_pair
        conn, lock = db_pair("insight")
        with lock:
            c = conn.cursor()
            for e in items:
                seq = _to_int(e.get("seq"))
                if seq is None or seq < 0:
                    continue
                node = str(e.get("node") or "").strip()
                dedup = f"{task_id}:b{node}:{seq}" if node else f"{task_id}:b{seq}"
                c.execute(_BROKER_INSERT_SQL, (
                    dedup,
                    task_id, seq, BROKER_SOURCE,
                    attr.get("repo_key", ""), attr.get("scene_id", ""),
                    attr.get("agent_type", ""), int(attr.get("engine_id", 0) or 0),
                    str(attr.get("user_id", "0") or "0"),
                    task_id,
                    str(e.get("domain") or ""),
                    _to_int(e.get("status")),
                    _to_int(e.get("upstream_ms")),
                    _to_int(e.get("stream_bytes")),
                    _to_int(e.get("client_aborted")),
                ))
                written += 1
            conn.commit()
    except Exception as e:
        log.warning(f"llm_usage: broker record failed task={task_id}: {e}")
        return 0
    log.info(f"llm_usage: broker meter rows={written} task={task_id}")
    return written


def task_model_summary(task_id: str, runtime_id: int = 0) -> Dict[str, Any]:
    agg: Dict[str, int] = {}
    agg_in: Dict[str, int] = {}
    agg_out: Dict[str, int] = {}
    usage_present = False
    try:
        for r in task_usage(task_id):
            usage_present = True
            mk = effective_model(r.get("model_key"), r.get("model_raw"))
            if mk == MODEL_UNKNOWN:
                continue
            in_toks = int(r.get("input_tokens") or 0)
            out_toks = int(r.get("output_tokens") or 0)
            toks = in_toks + out_toks
            agg[mk] = agg.get(mk, 0) + toks
            agg_in[mk] = agg_in.get(mk, 0) + in_toks
            agg_out[mk] = agg_out.get(mk, 0) + out_toks
    except Exception as e:
        log.warning(f"llm_usage: task_model_summary usage agg failed task={task_id}: {e}")
    if agg:
        ranked = sorted(agg.items(), key=lambda kv: (-kv[1], kv[0]))
        return {"model": ranked[0][0], "source": "usage", "usage_present": True,
                "models": [{"model": m, "tokens": _plain(t),
                            "input": _plain(agg_in.get(m, 0)),
                            "output": _plain(agg_out.get(m, 0))}
                           for m, t in ranked[:3]]}
    try:
        if runtime_id:
            from src.domains.runtime import public as runtime_public
            name = runtime_public.runtime_model_name_any(int(runtime_id))
            if name:
                return {"model": name, "source": "config", "models": [],
                        "usage_present": usage_present}
    except Exception as e:
        log.warning(f"llm_usage: task_model_summary config fallback failed task={task_id}: {e}")
    return {"model": "", "source": "unknown", "models": [],
            "usage_present": usage_present}

def _plain(v: Any) -> Any:
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    return v

def _dict_rows(cursor) -> List[Dict[str, Any]]:
    cols = [d[0] for d in cursor.description]
    return [{k: _plain(v) for k, v in zip(cols, r)} for r in cursor.fetchall()]

_USAGE_COLS = ("model_key, model_raw, source, turn,"
               " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
               " reasoning_tokens, cost_usd, cost_status")

def _query_usage(where: str = "", params: Sequence[Any] = (), order: str = " ORDER BY model_key, turn",
                 limit: int = 0) -> List[Dict[str, Any]]:
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        sql = f"SELECT {_USAGE_COLS} FROM obs_llm_usage" + where + order
        ps: List[Any] = list(params)
        if limit:
            sql += " LIMIT ?"
            ps.append(int(limit))
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(ps))
            return _dict_rows(c)
    except Exception as e:
        log.warning(f"llm_usage: read failed ({where.strip()[:40]}): {e}")
        return []

def task_usage(task_id: str) -> List[Dict[str, Any]]:
    return _query_usage(" WHERE task_id=? AND run_kind='task'", (str(task_id),))

def run_usage(run_kind: str, run_id: str) -> List[Dict[str, Any]]:
    return _query_usage(" WHERE run_kind=? AND run_id=?", (str(run_kind), str(run_id)))

def usage_by_kind(since: Optional[str] = None) -> List[Dict[str, Any]]:
    sql = ("SELECT run_kind, COUNT(*) AS rows_cnt, SUM(input_tokens) AS input_tokens,"
           " SUM(output_tokens) AS output_tokens, SUM(cache_read_tokens) AS cache_read_tokens,"
           " SUM(reasoning_tokens) AS reasoning_tokens FROM obs_llm_usage")
    params: List[Any] = []
    if since:
        sql += " WHERE created_at >= ?"
        params.append(since)
    sql += " GROUP BY run_kind ORDER BY (SUM(input_tokens)+SUM(output_tokens)) DESC"
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(params))
            return _dict_rows(c)
    except Exception as e:
        log.warning(f"llm_usage: usage_by_kind failed: {e}")
        return []

def summarize(repo_key: Optional[str] = None, since: Optional[str] = None,
              limit: int = 50, run_kind: Optional[str] = None) -> List[Dict[str, Any]]:
    sql = (
        "SELECT model_key, COUNT(*) AS calls,"
        " SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,"
        " SUM(cache_read_tokens) AS cache_read_tokens,"
        " SUM(cache_write_tokens) AS cache_write_tokens,"
        " SUM(reasoning_tokens) AS reasoning_tokens, SUM(cost_usd) AS cost_usd"
        " FROM obs_llm_usage WHERE 1=1")
    params: List[Any] = []
    if repo_key:
        sql += " AND repo_key=?"
        params.append(repo_key)
    if since:
        sql += " AND created_at >= ?"
        params.append(since)
    if run_kind:
        sql += " AND run_kind=?"
        params.append(str(run_kind))
    sql += " GROUP BY model_key ORDER BY (SUM(input_tokens)+SUM(output_tokens)) DESC LIMIT ?"
    params.append(int(limit))
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(params))
            cols = [d[0] for d in c.description]
            return [dict(zip(cols, r)) for r in c.fetchall()]
    except Exception as e:
        log.warning(f"llm_usage: summarize failed: {e}")
        return []
