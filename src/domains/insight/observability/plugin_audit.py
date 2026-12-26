
from __future__ import annotations

import hashlib
import json
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple

from src.kernel import db_registry
from src.kernel.config import log
from src.kernel.id_gen import uuid7_str

RETENTION_DAYS = 14
CLEANUP_INTERVAL_SEC = 3600
MAX_LIMIT = 500
DEFAULT_LIMIT = 100

FAILED_OUTCOMES = ("failed", "timeout")
VALID_OUTCOMES = ("success", "failed", "timeout")

#: 审计表名（owner=mgmt，见 configs/table_ownership.json；views 段登记 insight 只读）
#:
#: 访问一律经 `_mgmt_table()` 的 mgmt 域路由连接（`db_registry.cursor_for`）：表名以本常量
#: 拼进 SQL，`scripts/foreign_table_refs.py` 按 `FROM/JOIN <字面表名>` 统计——它看不见这张表
#: 的跨域读/写，该检查器对本表失明，不能用来判断归属合规（见 configs/table_ownership_notes.md
#: 的登记段）。
_TABLE = "grape_t_plugin_call_logs"

_mgmt_route_warned = False


def _warn_mgmt_unavailable(e: Exception) -> None:
    """mgmt 域连接不可用：告警一次（附 conn_facts 的 route/target_db），由调用点短路本次访问。

    读路径是高频入口（上报 / 控制台轮询），逐次告警会把真实连接告警淹掉。
    """
    global _mgmt_route_warned
    if _mgmt_route_warned:
        return
    _mgmt_route_warned = True
    log.warning(f"grape_t_plugin_call_logs mgmt connection unavailable: {e}; "
                f"{db_registry.conn_facts('mgmt')}")


@contextmanager
def _mgmt_table(write: bool = False):
    """审计表的访问通道：mgmt 域路由连接，表名一律裸写常量 `_TABLE`。

    表归 mgmt（`configs/table_ownership.json` 的 tables 段，views 段登记 insight 只读视图），
    insight 进程库里没有它——读/写只能经 kernel.db_registry 取 mgmt 的游标
    （单库/本域 → 进程主库；跨域有 DSN → 域连接，连接已绑定该库，故表名不带库前缀）。

    mgmt 连接取不到 → 统一抛 DomainUnavailable 交调用点短路：缺 DSN 时 route_of 直接抛该异常，
    域连接建不起来（配置/鉴权错误被停用、临时失败在退避）时 cursor_for 抛 RuntimeError，
    两者是同一件事的两种报法。禁止回落进程库——回落会把「表不存在」吞成空统计。
    SQL 错误不在本函数内捕获，随调用点各自的 except 处理。
    """
    with ExitStack() as stack:
        try:
            c = stack.enter_context(db_registry.cursor_for("mgmt", write=write))
        except db_registry.DomainUnavailable:
            raise
        except RuntimeError as e:
            raise db_registry.DomainUnavailable("mgmt", str(e)) from e
        yield c


def redact(text: str) -> str:
    from src.domains.insight.observability.logs import redact as _redact
    return _redact(text)


def normalize_outcome(rec: Dict[str, Any]) -> str:
    oc = str(rec.get("outcome") or "").strip().lower()
    if oc in VALID_OUTCOMES:
        return oc
    try:
        exit_code = int(rec.get("exit_code") or 0)
    except (TypeError, ValueError):
        exit_code = 0
    return "success" if exit_code == 0 else "failed"


def _dedup_key(rec: Dict[str, Any]) -> str:
    raw = "|".join(str(x) for x in (
        rec.get("ts") or "", rec.get("plugin") or "", rec.get("command") or "",
        rec.get("adapter") or "", rec.get("runtime_id") or 0,
        rec.get("task_id") or "", rec.get("exit_code") or 0,
        rec.get("duration_ms") or 0, rec.get("outcome") or ""))
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:24]


def _norm_ts(ts: Any) -> str:
    s = str(ts or "").strip()
    if s:
        try:
            from src.kernel.time_utils import normalize_event_time
            _n = normalize_event_time(s)
            if isinstance(_n, str) and _n:
                return _n
        except Exception:
            pass
        return s
    return datetime.now(timezone.utc).isoformat()


def _to_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default



def ingest(records: List[Dict[str, Any]], default_runtime_id: int = 0) -> int:
    if not records:
        return 0
    from src.kernel.session_manager import _is_mysql_backend

    rows: List[Tuple[Any, ...]] = []
    seen = set()
    for r in records:
        plugin = str(r.get("plugin") or "").strip()
        if not plugin:
            continue
        ts = _norm_ts(r.get("ts"))
        outcome = normalize_outcome(r)
        err = r.get("error_json")
        if err is not None and not isinstance(err, str):
            try:
                err = json.dumps(err, ensure_ascii=False)
            except Exception:
                err = ""
        err = redact(str(err or ""))[:4000]
        runtime_id = _to_int(r.get("runtime_id"))
        if not runtime_id:
            runtime_id = _to_int(default_runtime_id)
        rec_key = dict(r)
        rec_key["outcome"] = outcome
        key = _dedup_key(rec_key)
        if key in seen:
            continue
        seen.add(key)
        rows.append((uuid7_str(), key, ts, plugin[:128], str(r.get("command") or "")[:256],
                     str(r.get("adapter") or "")[:32], _to_int(r.get("duration_ms")),
                     _to_int(r.get("exit_code")), outcome, runtime_id,
                     str(r.get("task_id") or "")[:64], str(r.get("repo_key") or "")[:256],
                     err))

    if not rows:
        return 0
    n = 0
    try:
        with _mgmt_table(write=True) as c:
            ins = (f"INSERT INTO {_TABLE} (id, dedup_key, ts, plugin, command, adapter,"
                   " duration_ms, exit_code, outcome, runtime_id, task_id, repo_key, error_json)"
                   " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")
            if _is_mysql_backend():
                ins = ins.replace("INSERT INTO", "INSERT IGNORE INTO")
            else:
                ins = ins.replace("INSERT INTO", "INSERT OR IGNORE INTO")
            for row in rows:
                try:
                    c.execute(ins, row)
                    n += int(c.rowcount if c.rowcount is not None else 1)
                except Exception:
                    pass
            db.commit()
    except Exception as e:
        log.warning(f"grape_t_plugin_call_logs ingest failed ({len(rows)} rows): {e}")
        return 0
    return n



def _visible_repo_keys(user: Dict[str, Any]) -> List[str]:
    from src.domains.insight.observability.overview import visible_repo_keys
    return visible_repo_keys(user)


def query(user: Dict[str, Any], plugin: str = "", command: str = "", adapter: str = "",
          exit_code: int | None = None, outcome: str = "", repo: str = "",
          task_id: str = "", q: str = "", since: str = "", until: str = "",
          duration_min: int | None = None, duration_max: int | None = None,
          limit: int = DEFAULT_LIMIT, offset: int = 0) -> Dict[str, Any]:
    from src.domains.insight.observability.overview import RepoNotVisible
    from src.domains.insight.observability.time_window import resolve_window
    from src.kernel.repo_key import to_repo_key

    since, until = resolve_window(since, until)
    visible = set(_visible_repo_keys(user))
    if repo:
        want = {to_repo_key(repo), to_repo_key(repo, "github")}
        hit = sorted(want & visible)
        if not hit:
            raise RepoNotVisible(repo)
        visible = set(hit)
    if not visible:
        return {"total": 0, "items": [], "facets": {"plugins": [], "adapters": [], "outcomes": {}},
                "limit": max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT)), "offset": 0,
                "since": since, "until": until, "scoped_repos": 0}

    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    offset = max(0, int(offset or 0))
    ph = ",".join("?" * len(visible))
    where = [f"repo_key IN ({ph})"]
    params: List[Any] = sorted(visible)
    if plugin:
        where.append("plugin=?")
        params.append(plugin)
    if command:
        where.append("command=?")
        params.append(command)
    if adapter:
        where.append("adapter=?")
        params.append(adapter)
    if exit_code is not None:
        where.append("exit_code=?")
        params.append(int(exit_code))
    if duration_min is not None:
        where.append("duration_ms >= ?")
        params.append(int(duration_min))
    if duration_max is not None:
        where.append("duration_ms <= ?")
        params.append(int(duration_max))
    if outcome:
        oc = outcome.strip().lower()
        if oc in VALID_OUTCOMES:
            where.append("outcome=?")
            params.append(oc)
    if task_id:
        where.append("task_id=?")
        params.append(task_id)
    if q:
        where.append("(command LIKE ? OR plugin LIKE ? OR error_json LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
    if since:
        where.append("ts >= ?")
        params.append(since)
    if until:
        where.append("ts <= ?")
        params.append(until)
    wsql = " AND ".join(where)

    items: List[Dict[str, Any]] = []
    total = 0
    try:
        with _mgmt_table() as c:
            c.execute(f"SELECT COUNT(*) FROM {_TABLE} WHERE {wsql}", tuple(params))
            total = int(c.fetchone()[0])
            c.execute(
                "SELECT id, ts, plugin, command, adapter, duration_ms, exit_code, outcome,"
                " runtime_id, task_id, repo_key, error_json"
                f" FROM {_TABLE} WHERE {wsql} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                tuple(params + [limit, offset]))
            cols = [d[0] for d in c.description]
            for r in c.fetchall():
                d = dict(zip(cols, r))
                d["error_json"] = redact(d.get("error_json") or "")
                items.append(d)
    except db_registry.DomainUnavailable as e:
        _warn_mgmt_unavailable(e)
        return {"total": 0, "items": [], "facets": {"plugins": [], "adapters": [], "outcomes": {}},
                "limit": limit, "offset": offset, "scoped_repos": len(visible)}
    except Exception as e:
        log.warning(f"grape_t_plugin_call_logs query failed: {e}")

    facets = {"plugins": [], "adapters": [], "outcomes": {}}
    try:
        with _mgmt_table() as c:
            c.execute(f"SELECT plugin, COUNT(*) FROM {_TABLE} WHERE {wsql}"
                      " GROUP BY plugin ORDER BY 2 DESC LIMIT 100", tuple(params))
            facets["plugins"] = [r[0] for r in c.fetchall() if r[0]]
            c.execute(f"SELECT DISTINCT adapter FROM {_TABLE} WHERE {wsql}"
                      " LIMIT 50", tuple(params))
            facets["adapters"] = sorted([r[0] for r in c.fetchall() if r[0]])
            c.execute(f"SELECT outcome, COUNT(*) FROM {_TABLE} WHERE {wsql}"
                      " GROUP BY outcome", tuple(params))
            facets["outcomes"] = {r[0]: int(r[1]) for r in c.fetchall()}
    except db_registry.DomainUnavailable as e:
        _warn_mgmt_unavailable(e)
    except Exception:
        pass
    return {"total": total, "items": items, "facets": facets,
            "limit": limit, "offset": offset, "scoped_repos": len(visible),
            "since": since, "until": until}



def _failed_sum_sql() -> str:
    ph = ",".join("?" * len(FAILED_OUTCOMES))
    return f"SUM(CASE WHEN outcome IN ({ph}) THEN 1 ELSE 0 END)", list(FAILED_OUTCOMES)


MAX_RANGE_HOURS = 24 * 30
_SERIES_HOURLY_MAX_HOURS = 72


def _series_width_seconds(range_hours: int, buckets: int) -> int:
    span = max(1, int(range_hours)) * 3600
    width = 3600 if range_hours <= _SERIES_HOURLY_MAX_HOURS else 86400
    if buckets and buckets > 0:
        natural = (span + width - 1) // width
        if natural > int(buckets):
            width = max(width, (span + int(buckets) - 1) // int(buckets))
    return max(1, width)


def stats(user: Dict[str, Any], range_hours: int = 24, ts_end: str = "",
          repo: str = "", include_last_called: bool = False,
          include_series: bool = False, buckets: int = 0) -> Dict[str, Any]:
    from src.domains.insight.observability.overview import RepoNotVisible
    from src.kernel.repo_key import to_repo_key

    visible = set(_visible_repo_keys(user))
    if repo:
        want = {to_repo_key(repo), to_repo_key(repo, "github")}
        hit = sorted(want & visible)
        if not hit:
            raise RepoNotVisible(repo)
        visible = set(hit)
    _range = max(1, min(int(range_hours or 24), MAX_RANGE_HOURS))
    end_s = str(ts_end or "").strip()
    end_dt = datetime.fromisoformat(end_s) if end_s else datetime.now(timezone.utc)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    start_dt = end_dt - timedelta(hours=_range)
    start = start_dt.isoformat()
    want_series = bool(include_series) or int(buckets or 0) > 0
    want_last_called = bool(include_last_called) or want_series

    empty = {"range_hours": _range, "plugins": [], "total_calls": 0, "total_failed": 0}
    if not visible:
        return empty
    ph = ",".join("?" * len(visible))
    fail_sql, fail_params = _failed_sum_sql()
    sql = ("SELECT plugin, COUNT(*), " + fail_sql + ", AVG(duration_ms)"
           + (", MAX(ts)" if want_last_called else "")
           + " FROM grape_t_plugin_call_logs WHERE repo_key IN (" + ph + ") AND ts >= ? AND ts <= ?"
           " GROUP BY plugin ORDER BY 2 DESC")
    params = fail_params + sorted(visible) + [start, end_dt.isoformat()]
    plugins: List[Dict[str, Any]] = []
    try:
        with _mgmt_table() as c:
            sql = ("SELECT plugin, COUNT(*), " + fail_sql + ", AVG(duration_ms)"
                   + (", MAX(ts)" if want_last_called else "")
                   + f" FROM {_TABLE} WHERE repo_key IN (" + ph + ") AND ts >= ? AND ts <= ?"
                   " GROUP BY plugin ORDER BY 2 DESC")
            # 占位符顺序：IN(?,?)（SELECT 聚合里）→ 仓库 IN → 时间窗两端
            params = fail_params + sorted(visible) + [start, end_dt.isoformat()]
            c.execute(sql, tuple(params))
            for row in c.fetchall():
                name, calls, failed, avg_ms = row[:4]
                calls_i, failed_i = int(calls or 0), int(failed or 0)
                entry = {
                    "plugin": name,
                    "calls": calls_i,
                    "failed": failed_i,
                    "failure_rate": round(failed_i / calls_i, 4) if calls_i else 0.0,
                    "avg_duration_ms": int(avg_ms or 0),
                }
                if want_last_called:
                    entry["last_called_at"] = str(row[4] or "") or None
                plugins.append(entry)
    except db_registry.DomainUnavailable as e:
        _warn_mgmt_unavailable(e)
        return empty
    except Exception as e:
        log.warning(f"grape_t_plugin_call_logs stats failed: {e}")
        return empty
    if want_series:
        width = _series_width_seconds(_range, int(buckets or 0))
        n = max(1, (int((end_dt - start_dt).total_seconds()) + width - 1) // width)
        series_map: Dict[str, List[Dict[str, Any]]] = {
            p["plugin"]: [{"bucket": (start_dt + timedelta(seconds=i * width)).isoformat(),
                           "calls": 0, "failed": 0} for i in range(n)]
            for p in plugins
        }
        try:
            with _mgmt_table() as c:
                c.execute(f"SELECT plugin, ts, outcome FROM {_TABLE}"
                          f" WHERE repo_key IN ({ph}) AND ts >= ? AND ts <= ?",
                          tuple(sorted(visible) + [start, end_dt.isoformat()]))
                rows = c.fetchall()
            for name, ts, outcome in rows or []:
                pl = series_map.get(str(name))
                if pl is None:
                    continue
                try:
                    dt = datetime.fromisoformat(str(ts))
                except (TypeError, ValueError):
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                delta = (dt - start_dt).total_seconds()
                if delta < 0 or delta > int((end_dt - start_dt).total_seconds()):
                    continue
                idx = min(int(delta // width), n - 1)
                pl[idx]["calls"] += 1
                if str(outcome) in FAILED_OUTCOMES:
                    pl[idx]["failed"] += 1
        except db_registry.DomainUnavailable as e:
            # 序列与聚合走同一个域连接：不可用要按「连接不可用」归因（warn-once 带 conn_facts），
            # 否则连接问题只剩一条 "series failed"，与真正的 SQL 失败混同
            _warn_mgmt_unavailable(e)
        except Exception as e:
            log.warning(f"grape_t_plugin_call_logs stats series failed: {e}")
        for p in plugins:
            p["series"] = series_map.get(p["plugin"], [])
    return {"range_hours": _range, "plugins": plugins,
            "total_calls": sum(p["calls"] for p in plugins),
            "total_failed": sum(p["failed"] for p in plugins)}



SELF_REPORT_SOURCE = "runtime_self_report"


def _parse_self_report(raw: Any) -> Dict[str, Dict[str, str]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError) as _je:
            log.warning(f"plugin self-report json ignored: {_je}")
            return {}
    if not isinstance(raw, list):
        return {}
    out: Dict[str, Dict[str, str]] = {}
    for item in raw:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            out[name] = {"version": str(item.get("version") or "").strip()}
        elif isinstance(item, str):
            name = item.strip()
            if name:
                out[name] = {"version": ""}
    return out


def coverage(user: Dict[str, Any], repo: str = "",
             include_disabled: bool = False) -> Dict[str, Any]:
    from src.domains.insight.observability.overview import _scope_keys

    repo_keys = _scope_keys(user, repo)

    engines: List[Dict[str, Any]] = []
    try:
        from src.domains.insight.observability.overview import is_personal_scope
        from src.domains.runtime import public as runtime_public
        org_id = str(user.get("org_id") or "")
        cred_ids = runtime_public.credential_ids_visible(
            org_id=org_id, personal_org=is_personal_scope(org_id),
            uname=str(user.get("username") or ""), repo_keys=repo_keys)
        for rid, name, display, status, healthy, last_seen, self_report in \
                runtime_public.plugin_coverage_engine_rows_any(cred_ids):
            engines.append({
                "runtime_id": int(rid),
                "engine_name": str(display or name or ""),
                "status": str(status or "offline"),
                "healthy": bool(int(healthy or 0)),
                "last_seen_at": (str(last_seen) if last_seen else None),
                "_report": _parse_self_report(self_report),
            })
    except Exception as e:
        log.warning(f"plugin coverage engines failed: {e}")

    disabled: set = set()
    if not include_disabled:
        try:
            from src.domains.runtime.engine.plugin_state import _read_disabled_plugin_names
            disabled = _read_disabled_plugin_names()
        except Exception as e:
            log.warning(f"plugin coverage disabled names failed: {e}")

    rows: List[Dict[str, Any]] = []
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT name, version, display_name, status FROM grape_t_plugin_registry"
                      " ORDER BY name")
            for name, version, display_name, status in c.fetchall():
                pname = str(name or "")
                if not pname or (not include_disabled and pname in disabled):
                    continue
                cells: Dict[str, Dict[str, str]] = {}
                for eng in engines:
                    reported = (eng["_report"] or {}).get(pname)
                    if reported is not None:
                        cells[str(eng["runtime_id"])] = {
                            "presence": "present",
                            "version": reported.get("version") or "",
                            "source": SELF_REPORT_SOURCE,
                        }
                    else:
                        cells[str(eng["runtime_id"])] = {
                            "presence": "missing",
                            "version": "",
                            "source": SELF_REPORT_SOURCE,
                        }
                rows.append({
                    "plugin": pname,
                    "display_name": str(display_name or ""),
                    "version": str(version or ""),
                    "status": str(status or "installed"),
                    "cells": cells,
                })
    except Exception as e:
        log.warning(f"plugin coverage registry rows failed: {e}")

    for eng in engines:
        eng.pop("_report", None)
    return {"engines": engines, "rows": rows,
            "include_disabled": bool(include_disabled), "repo": str(repo or "")}


def runtime_stats(runtime_id: int, window_hours: int = 1) -> Dict[str, Any]:
    if not runtime_id:
        return {"calls": 0, "failed": 0, "failure_rate": 0.0}
    _range = max(1, min(int(window_hours or 1), 24 * 30))
    start = (datetime.now(timezone.utc) - timedelta(hours=_range)).isoformat()
    fail_sql, fail_params = _failed_sum_sql()
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(fail_params + [int(runtime_id), start]))
            row = c.fetchone()
            calls = int(row[0] or 0) if row else 0
            failed = int(row[1] or 0) if row else 0
            return {"calls": calls, "failed": failed,
                    "failure_rate": round(failed / calls, 4) if calls else 0.0}
    except db_registry.DomainUnavailable as e:
        _warn_mgmt_unavailable(e)
        return {"calls": 0, "failed": 0, "failure_rate": 0.0}
    except Exception as e:
        log.warning(f"grape_t_plugin_call_logs runtime_stats failed (runtime={runtime_id}): {e}")
        return {"calls": 0, "failed": 0, "failure_rate": 0.0}



_last_cleanup = 0.0


def cleanup(days: int = RETENTION_DAYS) -> int:
    from src.kernel.session_manager import db, db_lock
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        with _mgmt_table(write=True) as c:
            c.execute(f"DELETE FROM {_TABLE} WHERE ts < ?", (cutoff,))
            n = int(c.rowcount or 0)
        return n
    except db_registry.DomainUnavailable as e:
        _warn_mgmt_unavailable(e)
        return 0
    except Exception as e:
        log.warning(f"grape_t_plugin_call_logs cleanup failed: {e}")
        return 0


def maybe_cleanup(interval: int = CLEANUP_INTERVAL_SEC) -> int:
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < interval:
        return 0
    _last_cleanup = now
    return cleanup()
