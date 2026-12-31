"""Runtime 域公共出口。

数值来源（B2 台账）：
- CREDENTIAL_REJECT_REASON_MAX_CHARS（GRAPE_CREDENTIAL_REJECT_REASON_MAX_CHARS）：未配置/非法=不截断；来源=五源登记：<undecided: 缺 credential_reject_reason 字段消费方展示长度约束>；待决策占位，非最终策略值；env 配置正整数时按该长度截断；登记见 docs/issue-8051/pending-values.md。
"""
from __future__ import annotations
from src.kernel.config import log

import json
import os
import time
import threading
from contextlib import contextmanager
from typing import Any

try:
    from fastapi import Request
except ImportError:
    Request = Any

from src.kernel import db_registry
from src.kernel.issue_ident import card_stage_for_new_issue
from src.kernel.log_dedupe import WindowDeduper
from src.kernel.task_states import TERMINAL_TASK_STATUSES
from src.domains.runtime.search_policy import (
    SearchTimeoutError,
    global_event_limit,
    guard_search_cursor,
    mysql_backend,
    run_search,
    search_max_results,
    search_timeout_detail,
)
from src.domains.runtime.search_sql import (
    events_search_clause,
    global_event_query,
)

ENV_CREDENTIAL_REJECT_REASON_MAX_CHARS = "GRAPE_CREDENTIAL_REJECT_REASON_MAX_CHARS"


def _credential_reject_reason_max_chars() -> int | None:
    """Optional positive cap for stored reject reason; unset means no truncation.

    B2 pending value (docs/issue-8051/pending-values.md): no unsourced numeric
    default enters runtime behaviour. Configure the env var explicitly to bound
    the stored text.
    """
    raw = (os.environ.get(ENV_CREDENTIAL_REJECT_REASON_MAX_CHARS) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        log.warning(f"{ENV_CREDENTIAL_REJECT_REASON_MAX_CHARS}={raw!r} not integer; "
                    "keeping full reject reason (pending measurement)")
        return None
    if value <= 0:
        log.warning(f"{ENV_CREDENTIAL_REJECT_REASON_MAX_CHARS}={value} must be positive; "
                    "keeping full reject reason (pending measurement)")
        return None
    return value


def restore_device_state_by_id_cursor(c, credential_id: int, now: str) -> int:
    c.execute("UPDATE runtime_credentials SET device_state='active', device_state_at=?"
              " WHERE id=? AND status='active' AND device_state!='active'",
              (now, int(credential_id)))
    return int(getattr(c, "rowcount", 0) or 0)


def restore_device_state_by_device_cursor(c, hostname: str, now: str,
                                          placeholder: str = "?") -> int:
    c.execute("UPDATE runtime_credentials SET device_state='active', device_state_at="
              + placeholder + " WHERE device_name=" + placeholder
              + " AND scope='global' AND status='active' AND device_state!='active'",
              (now, hostname))
    return int(getattr(c, "rowcount", 0) or 0)


CHAT_ENGINE_UNAVAILABLE_REPLY = (
    "⚠️ 引擎查询失败或无可用引擎，请重试，或在「Workers 设备」页检查引擎接入"
)


def _rows(cur) -> list[dict[str, Any]]:
    cols = [d[0] for d in (cur.description or [])]
    return [dict(zip(cols, r)) for r in cur.fetchall()] if cols else []


def distributed_lock(name: str, ttl: int = 600):
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock
    return run_with_distributed_lock(name, ttl=ttl)


def reject_pull_credential(request, token: str, reason: str,
                           detail: dict | None = None) -> None:
    from fastapi import HTTPException as _HX
    from fastapi.requests import Request as _Req
    _d = detail or {"code": 401, "message": "invalid runtime credential"}
    if not isinstance(request, _Req):
        raise _HX(status_code=401, detail=_d)
    from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate as _gate
    from src.domains.runtime.routes.runtime import (
        _auth_failure_key, _auth_throttled_exc, _client_ip, _peer_ip)
    ip = _auth_failure_key(request)
    _banned = _gate.check_banned(ip)
    if _banned:
        raise _auth_throttled_exc(_banned, ban_key=ip, peer=_peer_ip(request))
    import hashlib as _hl
    row = None
    hash8 = "badprefix"
    if token:
        if not token.startswith("rta_"):
            reason = "bad_prefix"
        else:
            h = _hl.sha256(token.encode()).hexdigest()
            hash8 = h[:8]
            row = read_one_any("runtime_credential_row_by_hash", (h,))
            if row and (row[3] or "") != "active":
                reason = "inactive" if reason in ("bad_prefix",) else reason
    fp = "none"
    _record = None
    ip_log = _client_ip(request)
    _path = request.url.path if request.url else ""
    method = (request.method or "").upper()
    try:
        from src.domains.insight.public import (
            clean_runtime_credential_ip as _cip,
            clean_runtime_credential_path as _cpath,
            record_runtime_credential_reject as _rec,
            token_fingerprint as _tfp)
        ip_log = _cip(ip_log)
        _path = _cpath(_path)
        fp = _tfp(token) if token else "none"
        _record = _rec
    except Exception as _ie:
        log.debug(f"pull credential reject diagnostics unavailable: {_ie}")
    credential_id = int(row[0]) if row else 0
    credential_status = str(row[3] or "") if row else ""
    if credential_id:
        try:
            record_credential_reject_state(credential_id, reason)
        except Exception as _se:
            log.warning(f"pull credential reject state persist failed: "
                        f"{type(_se).__name__}: {_se}")
    outcome = _gate.record_failure(ip, fp, _path, peer=_peer_ip(request))
    if outcome.log_line:
        log.warning(outcome.log_line + f" pull reason={reason} hash8={hash8}"
                    f" cred_id={credential_id} status={credential_status}")
    if _record is not None:
        try:
            _record(token=token, ip=ip_log, method=method, path=_path,
                    reason=reason, credential_id=credential_id,
                    credential_status=credential_status)
        except Exception as _le:
            log.debug(f"pull credential reject ledger skipped: {_le}")
    if outcome.retry_after:
        raise _auth_throttled_exc(outcome.retry_after, ban_key=ip,
                                  peer=_peer_ip(request))
    raise _HX(status_code=401, detail=_d)


def available() -> bool:
    from src.kernel import db_registry
    return db_registry.uses_own_dsn("runtime")


def list_runtimes(org_id: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
    sql = ("SELECT id, name, display_name, runtime_type, status, org_id, owner_id, repo_key, "
           "healthy, last_seen_at, spawn_fail_degraded_at, updated_at "
           "FROM agent_runtimes")
    args: list[Any] = []
    if org_id is not None:
        sql += " WHERE org_id=%s"
        args.append(org_id)
    sql += " ORDER BY id DESC LIMIT %s"
    args.append(int(limit))
    with db_registry.cursor("runtime") as c:
        c.execute(sql, tuple(args))
        return _rows(c)


_RUNTIME_COLS = (
    "id", "name", "display_name", "installed", "cli_path", "version", "healthy",
    "pip_package", "updated_at", "scope", "owner_id", "credential_id", "status",
    "last_seen_at", "local_skills", "skill_scan_result", "agent_tags", "host_name",
    "max_concurrent", "scene_tags", "alias", "worker_version", "org_id",
    "spawn_fail_degraded_at", "detached_from_scenes_at", "probe_spawn_fail_count",
    "engine_uid",
    "model_alignment", "model_alignment_reason", "model_checked_at",
    "credential_uid",
    "broadcast_enabled",
    "backend_reason",
)

RUNTIME_COL_INDEX = {name: idx for idx, name in enumerate(_RUNTIME_COLS)}


def list_runtimes_rows(scope: str | None = "global", owner_id: str = "") -> list[tuple]:
    cols = ", ".join(_RUNTIME_COLS)
    if scope is None:
        sql = f"SELECT {cols} FROM agent_runtimes ORDER BY name"
        args: tuple = ()
    else:
        sql = (f"SELECT {cols} FROM agent_runtimes "
               f"WHERE scope=%s AND (owner_id=%s OR owner_id='') ORDER BY name")
        args = (scope, owner_id)
    with db_registry.cursor("runtime") as c:
        c.execute(sql, args)
        return [tuple(r) for r in c.fetchall()]


def get_runtime(runtime_id: int) -> dict[str, Any]:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT * FROM agent_runtimes WHERE id=%s", (runtime_id,))
        rows = _rows(c)
        return rows[0] if rows else {}


_SANDBOX_TABLE_DOMAINS = ("runtime",)


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _fetch_sandbox_table(sql: str, params=()) -> tuple[list[tuple], str]:
    with db_registry.cursor_for("runtime") as c:
        c.execute(sql, params)
        return list(c.fetchall() or []), "runtime"


def sandbox_freshness(observed_at: str = "", worker_online: bool | None = None) -> str:
    if worker_online is False:
        return "unknown"
    import os
    from datetime import datetime, timezone
    _raw = str(observed_at or "").strip()
    if not _raw:
        return "unknown"
    try:
        _dt = datetime.fromisoformat(_raw.replace("Z", "+00:00"))
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        _age = max(0.0, (datetime.now(timezone.utc) - _dt).total_seconds())
    except Exception:
        return "unknown"
    _fresh = max(10, int(os.environ.get("SANDBOX_FRESH_SECONDS", "90") or "90"))
    _stale = max(_fresh, int(os.environ.get("SANDBOX_STALE_SECONDS", "600") or "600"))
    if _age <= _fresh:
        return "fresh"
    if _age <= _stale:
        return "stale"
    return "unknown"


def cloud_sandboxes_for_provider(provider_id: str, page: int = 1, page_size: int = 20,
                                state: str = "", q: str = "") -> dict:
    pid = str(provider_id or "").strip()
    if not pid:
        return {"total": 0, "page": 1, "page_size": page_size, "sandboxes": []}
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 20)))
    base_where = "WHERE provider_id=?"
    base_params: list = [pid]
    q = (q or "").strip()
    if q:
        like = f"%{q}%"
        base_where += (" AND (sandbox_id LIKE ? OR task_id LIKE ? OR template_name LIKE ? "
                       "OR template_id LIKE ? OR engine_type LIKE ? OR origin_job_id LIKE ?)")
        base_params.extend([like] * 6)
    where = base_where
    params = list(base_params)
    if state:
        where += " AND state=?"
        params.append(str(state))
    with db_registry.cursor_for("runtime") as c:
        c.execute(f"SELECT COUNT(*) FROM grape_t_cloud_sandboxes {where}", tuple(params))
        total = int((c.fetchone() or [0])[0] or 0)
        c.execute("SELECT state, COUNT(*) FROM grape_t_cloud_sandboxes " + base_where +
                  " GROUP BY state", tuple(base_params))
        counts = {str(r[0] or ''): int(r[1] or 0) for r in (c.fetchall() or [])}
        offset = (page - 1) * page_size
        c.execute(
            "SELECT sandbox_id, template_id, template_name, engine_type, state, "
            "created_at, last_refresh_at, task_id, repo_key, last_error, provider_id, "
            "desired_state, observed_at, worker_id, generation, origin_kind, origin_job_id "
            f"FROM grape_t_cloud_sandboxes {where} "
            "ORDER BY created_at DESC LIMIT ? OFFSET ?",
            tuple(params + [page_size, offset]))
        cols = ("sandbox_id", "template_id", "template_name", "engine_type", "state",
                "created_at", "last_refresh_at", "task_id", "repo_key", "last_error",
                "provider_id", "desired_state", "observed_at", "worker_id", "generation",
                "origin_kind", "origin_job_id")
        rows = [dict(zip(cols, r)) for r in (c.fetchall() or [])]
    _worker_online = None
    try:
        from src.domains.mgmt.public import sandbox_provider_credential_ids
        _cid = int((sandbox_provider_credential_ids([pid]) or {}).get(pid) or 0)
        if _cid:
            _seen = ""
            for _cr in (list_runtime_credentials() or []):
                if int(_cr.get("id") or 0) == _cid:
                    _seen = str(_cr.get("last_seen_at") or "")
                    break
            if _seen:
                import datetime as _dt
                _age = (_dt.datetime.now(_dt.timezone.utc) -
                        _dt.datetime.fromisoformat(_seen.replace("Z", "+00:00"))).total_seconds()
                _worker_online = _age <= 90
    except Exception:
        _worker_online = None
    for _r in rows:
        _obs = str(_r.get("observed_at") or "")
        _r["observed_state"] = _r.get("state") or ""
        _r["freshness"] = sandbox_freshness(_obs, _worker_online) if _obs else "unknown"
        _r["generation"] = int(_r.get("generation") or 0)
        _r["terminal"] = _r["observed_state"] in ("killed", "lost")
    return {"total": total, "page": page, "page_size": page_size,
            "counts": counts, "sandboxes": rows}


def cloud_sandboxes_active_count(provider_ids) -> int:
    keys = [str(x) for x in (provider_ids or []) if x]
    if not keys:
        return 0
    rows, _dom = _cloud_sandbox_open_rows(keys)
    if not rows:
        return 0
    live, _stale = _partition_sandbox_rows(rows, _active_window_s())
    return len(live)


def runtime_info_provider_id(runtime_info) -> str:
    if not runtime_info:
        return ""
    try:
        data = json.loads(runtime_info) if isinstance(runtime_info, str) else runtime_info
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("provider_id") or "").strip()


def runtime_info_platform(runtime_info) -> str:
    if not runtime_info:
        return ""
    try:
        data = json.loads(runtime_info) if isinstance(runtime_info, str) else runtime_info
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("platform") or "").strip()


_INFLIGHT_TASK_STATES = ("dispatched", "running")


def _cloud_engine_ids_of(provider_ids) -> list:
    keys = {str(x) for x in (provider_ids or []) if str(x or "").strip()}
    if not keys:
        return []
    try:
        raw, _dom = _fetch_sandbox_table(
            "SELECT id, runtime_info FROM agent_runtimes WHERE runtime_type='cloud'")
    except Exception as _e:
        log.warning(f"cloud sandbox inflight: engine rows failed: {_e}")
        raise
    out = []
    for rid, rinfo in raw or []:
        if runtime_info_provider_id(rinfo) in keys:
            out.append(rid)
    return out


def _ledger_task_ids(provider_ids) -> set:
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return set()
    ph = ",".join(["?"] * len(keys))
    raw, _dom = _fetch_sandbox_table(
        f"SELECT task_id FROM grape_t_cloud_sandboxes WHERE provider_id IN ({ph}) "
        f"AND task_id!=''", tuple(keys))
    return {str(r[0]).strip() for r in (raw or []) if r and str(r[0] or "").strip()}


def cloud_sandbox_inflight_claims(provider_ids, exclude_task_ids=()) -> int:
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return 0
    excl = {str(x) for x in (exclude_task_ids or []) if str(x or "").strip()}
    engine_ids = _cloud_engine_ids_of(keys)
    if not engine_ids:
        return 0
    ph = ",".join(["?"] * len(engine_ids))
    states = ",".join(["?"] * len(_INFLIGHT_TASK_STATES))
    raw, _dom = _fetch_sandbox_table(
        f"SELECT id FROM agent_tasks WHERE status IN ({states}) "
        f"AND runtime_id IN ({ph})",
        tuple(_INFLIGHT_TASK_STATES) + tuple(engine_ids))
    task_ids = {str(r[0]).strip() for r in (raw or []) if r and str(r[0] or "").strip()}
    task_ids -= excl
    if not task_ids:
        return 0
    return len(task_ids - _ledger_task_ids(keys))


def cloud_sandbox_inflight_claims_by_provider(provider_ids) -> dict:
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return {}
    key_set = set(keys)
    out = {k: 0 for k in keys}
    raw, _dom = _fetch_sandbox_table(
        "SELECT id, runtime_info FROM agent_runtimes WHERE runtime_type='cloud'")
    engine_provider = {}
    for rid, rinfo in raw or []:
        pid = runtime_info_provider_id(rinfo)
        if pid in key_set:
            engine_provider[rid] = pid
    if not engine_provider:
        return out
    ph = ",".join(["?"] * len(engine_provider))
    states = ",".join(["?"] * len(_INFLIGHT_TASK_STATES))
    raw_tasks, _dom = _fetch_sandbox_table(
        f"SELECT id, runtime_id FROM agent_tasks WHERE status IN ({states}) "
        f"AND runtime_id IN ({ph})",
        tuple(_INFLIGHT_TASK_STATES) + tuple(engine_provider))
    task_provider = {str(tid): engine_provider[rid]
                     for tid, rid in (raw_tasks or []) if rid in engine_provider}
    if not task_provider:
        return out
    ph2 = ",".join(["?"] * len(keys))
    raw_ledger, _dom = _fetch_sandbox_table(
        f"SELECT provider_id, task_id FROM grape_t_cloud_sandboxes "
        f"WHERE provider_id IN ({ph2}) AND task_id!=''", tuple(keys))
    ledger: dict = {}
    for pid, tid in raw_ledger or []:
        ledger.setdefault(str(pid), set()).add(str(tid))
    for tid, pid in task_provider.items():
        if tid not in (ledger.get(pid) or set()):
            out[pid] = out.get(pid, 0) + 1
    return out


def cloud_sandboxes_capacity_counts(provider_ids) -> dict:
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return {}
    ph = ",".join(["?"] * len(keys))
    raw, _dom = _fetch_sandbox_table(
        f"SELECT provider_id, id, sandbox_id, task_id, last_refresh_at, created_at "
        f"FROM grape_t_cloud_sandboxes WHERE provider_id IN ({ph}) "
        f"AND state IN ('creating','running')", tuple(keys))
    cols = ("provider_id", "id", "sandbox_id", "task_id", "last_refresh_at", "created_at")
    output = {k: 0 for k in keys}
    live, _stale = _partition_sandbox_rows(
        [dict(zip(cols, r)) for r in (raw or [])], _active_window_s())
    for r in live:
        pid = str(r.get("provider_id") or "")
        if pid in output:
            output[pid] = output.get(pid, 0) + 1
    try:
        inflight = cloud_sandbox_inflight_claims_by_provider(keys)
    except Exception as _e:
        log.warning(f"cloud sandbox inflight batch count failed: {_e}")
        inflight = {}
    for pid in keys:
        output[pid] = int(output.get(pid, 0) or 0) + max(0, int(inflight.get(pid, 0) or 0))
    return output


def cloud_sandboxes_capacity_count(provider_ids, exclude_task_ids=()) -> int:
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return 0
    live = _as_int(cloud_sandboxes_active_count(keys))
    inflight = cloud_sandbox_inflight_claims(keys, exclude_task_ids=exclude_task_ids)
    return live + max(0, _as_int(inflight))


def sandbox_provider_capacity_snapshot(provider_ids=None) -> list[dict]:
    try:
        from src.domains.mgmt import public as _mgmt
        rows = _mgmt.sandbox_provider_capacity_rows(provider_ids)
    except Exception as _e:
        log.warning(f"sandbox_provider_capacity_snapshot: provider rows failed: {_e}")
        return []
    out: list[dict] = []
    for pid, platform, max_sb in rows or []:
        pid = str(pid or "")
        ledger_active = 0
        try:
            ledger_active = _as_int(cloud_sandboxes_active_count([pid]))
            inflight = cloud_sandbox_inflight_claims([pid])
            active = ledger_active + max(0, inflight)
        except Exception as _e:
            log.warning(f"sandbox_provider_capacity_snapshot: count failed for {pid}: {_e}")
            active = 0
            inflight = 0
        _max = int(max_sb or 0)
        out.append({
            "provider_id": pid,
            "platform": platform or "",
            "max": _max,
            "active": int(active or 0),
            "ledger_active": int(ledger_active or 0),
            "inflight_claims": int(inflight or 0),
            "at_capacity": bool(_max > 0 and int(active or 0) >= _max),
        })
    return out


def _active_window_s() -> int:
    try:
        import os as _os
        return max(1, int(_os.environ.get("CLOUD_SANDBOX_ACTIVE_WINDOW_S", "1800")))
    except Exception:
        return 1800


_SANDBOX_TERMINAL_TASK_STATES = frozenset(TERMINAL_TASK_STATUSES)


def _cloud_sandbox_open_rows(provider_ids) -> tuple[list[dict[str, Any]], str]:
    keys = [str(x) for x in (provider_ids or []) if x]
    if not keys:
        return [], _SANDBOX_TABLE_DOMAINS[0]
    ph = ",".join(["?"] * len(keys))
    raw, dom = _fetch_sandbox_table(
        f"SELECT id, sandbox_id, task_id, last_refresh_at, created_at "
        f"FROM grape_t_cloud_sandboxes WHERE provider_id IN ({ph}) "
        f"AND state IN ('creating','running')", tuple(keys))
    cols = ("id", "sandbox_id", "task_id", "last_refresh_at", "created_at")
    return [dict(zip(cols, r)) for r in raw], dom


def _task_status_map(task_ids) -> dict[str, str]:
    ids = [str(x) for x in (task_ids or []) if x]
    if not ids:
        return {}
    ph = ",".join(["?"] * len(ids))
    raw, _dom = _fetch_sandbox_table(
        f"SELECT id, status FROM agent_tasks WHERE id IN ({ph})", tuple(ids))
    return {str(tid): str(status or "") for tid, status in raw}


def _partition_sandbox_rows(rows, window_s: int) -> tuple[list[dict], list[tuple[dict, str]]]:
    from datetime import datetime, timedelta, timezone

    rows = list(rows or [])
    if not rows:
        return [], []
    _window = max(1, int(window_s or 1800))
    _cutoff_dt = datetime.now(timezone.utc) - timedelta(seconds=_window)
    cutoff = _cutoff_dt.isoformat()
    _status = _task_status_map([r.get("task_id") or "" for r in rows])
    live: list[dict] = []
    stale: list[tuple[dict, str]] = []
    for r in rows:
        _tid = str(r.get("task_id") or "")
        if _tid and _tid in _status:
            _st = _status[_tid]
            if _st and _st not in _SANDBOX_TERMINAL_TASK_STATES:
                live.append(r)
            else:
                stale.append((r, f"task {_tid} terminal ({_st or 'unknown'})"))
            continue
        _lr = str(r.get("last_refresh_at") or "")
        if not _lr:
            stale.append((r, "last_refresh_at empty"))
            continue
        if len(_lr) < 19:
            stale.append((r, f"last_refresh_at malformed ({_lr[:32]})"))
            continue
        if _lr >= cutoff:
            live.append(r)
        else:
            stale.append((r, f"last_refresh_at {_lr} older than window {_window}s"))
    return live, stale


def reconcile_stale_cloud_sandboxes(provider_ids=None, window_s: int | None = None,
                                   full_scan: bool = False) -> dict[str, Any]:
    if provider_ids is not None and not provider_ids:
        return {"scanned": 0, "stale": 0, "updated": 0, "reasons": {}}
    if provider_ids is None and not full_scan:
        log.warning("reconcile_stale_cloud_sandboxes: full-table scan rejected "
                    "(provider_ids=None, full_scan not set) - returning no-op")
        return {"scanned": 0, "stale": 0, "updated": 0, "reasons": {}}
    rows, dom = (_cloud_sandbox_open_rows(provider_ids) if provider_ids
                 else _all_open_cloud_sandbox_rows())
    _live, _stale = _partition_sandbox_rows(
        rows, _active_window_s() if window_s is None else window_s)
    if not _stale:
        return {"scanned": len(rows), "stale": 0, "updated": 0, "reasons": {}}
    _reasons: dict[str, int] = {}
    _targets: list[tuple[Any, str]] = []
    for _row, _why in _stale:
        _rid = _row.get("id")
        if _rid is None or _rid == "":
            continue
        _targets.append((_rid, _why))
        _key = "task_terminal" if str(_why).startswith("task ") else (
            "last_refresh_at" if "last_refresh_at" in str(_why) else "unknown")
        _reasons[_key] = _reasons.get(_key, 0) + 1
    if not _targets:
        return {"scanned": len(rows), "stale": len(_stale), "updated": 0, "reasons": _reasons}
    updated = 0
    with db_registry.cursor_for("runtime", write=True) as c:
        for _rid, _why in _targets:
            c.execute("UPDATE grape_t_cloud_sandboxes SET state='stale', last_error=? "
                      "WHERE id=? AND state IN ('creating','running')",
                      (f"stale: {_why}"[:200], _rid))
            try:
                updated += int(c.rowcount or 0)
            except Exception:
                pass
    try:
        log.info(f"reconcile_stale_cloud_sandboxes: dom={dom} scanned={len(rows)} "
                 f"stale={len(_stale)} updated={updated} reasons={_reasons}")
    except Exception:
        pass
    return {"scanned": len(rows), "stale": len(_stale), "updated": updated, "reasons": _reasons}


def _all_open_cloud_sandbox_rows() -> tuple[list[dict[str, Any]], str]:
    raw, dom = _fetch_sandbox_table(
        "SELECT id, sandbox_id, task_id, last_refresh_at, created_at "
        "FROM grape_t_cloud_sandboxes WHERE state IN ('creating','running')")
    cols = ("id", "sandbox_id", "task_id", "last_refresh_at", "created_at")
    return [dict(zip(cols, r)) for r in raw], dom



def cloud_sandbox_kill_target(sandbox_id: str) -> dict[str, Any] | None:
    sid = str(sandbox_id or "").strip()
    if not sid:
        return None
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT id, sandbox_id, state, task_id, provider_id, repo_key "
                  "FROM grape_t_cloud_sandboxes WHERE sandbox_id=? LIMIT 1", (sid,))
        row = c.fetchone()
    if not row:
        return None
    return {"id": row[0], "sandbox_id": row[1], "state": str(row[2] or ""),
            "task_id": str(row[3] or ""), "provider_id": str(row[4] or ""),
            "repo_key": str(row[5] or "")}


def converge_admin_sandbox_kill(sandbox_id: str, *, actor: str = "",
                                reason: str = "admin_killed") -> dict[str, Any]:
    from datetime import datetime, timezone

    from src.kernel.ddl_safety import table_columns
    from src.kernel.sandbox_orphan import DESYNC_TASK_STATES

    sid = str(sandbox_id or "").strip()
    _reason = str(reason or "admin_killed")[:32]
    _actor = str(actor or "")[:191]
    _now = datetime.now(timezone.utc).isoformat()
    out: dict[str, Any] = {
        "status": "killed", "sandbox_id": sid, "sandbox_state": "",
        "task_id": "", "task_state": "", "task_converged": False,
        "applied": False, "already": False, "reason": _reason,
        "actor": _actor, "updated_at": _now,
    }
    if not sid:
        out["status"] = "not_found"
        out["sandbox_state"] = "not_found"
        return out
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("SELECT id, state, task_id FROM grape_t_cloud_sandboxes "
                  "WHERE sandbox_id=? LIMIT 1", (sid,))
        row = c.fetchone()
        if not row:
            out["status"] = "not_found"
            out["sandbox_state"] = "not_found"
            return out
        _rid, _state, _tid = row[0], str(row[1] or ""), str(row[2] or "")
        out["sandbox_state"] = _state or "unknown"
        out["task_id"] = _tid
        _applied = False
        if _state != "killed":
            _cols = {str(x) for x in table_columns(c, "grape_t_cloud_sandboxes")}
            _sets = ["state='killed'"]
            _params: list[Any] = []
            if "terminal_reason" in _cols:
                _sets.append("terminal_reason=?")
                _params.append(_reason)
            if "tombstone_at" in _cols:
                _sets.append("tombstone_at=?")
                _params.append(_now)
            if "last_refresh_at" in _cols:
                _sets.append("last_refresh_at=?")
                _params.append(_now)
            if "observed_at" in _cols:
                _sets.append("observed_at=?")
                _params.append(_now)
            if "desired_state" in _cols:
                _sets.append("desired_state='killed'")
            if "generation" in _cols:
                _sets.append("generation=COALESCE(generation,0)+1")
            if "updated_at" in _cols:
                _sets.append("updated_at=?")
                _params.append(_now)
            _params.append(_rid)
            c.execute(f"UPDATE grape_t_cloud_sandboxes SET {', '.join(_sets)} "
                      "WHERE id=? AND state<>'killed'", tuple(_params))
            _applied = int(getattr(c, "rowcount", 0) or 0) > 0
            if _applied:
                out["sandbox_state"] = "killed"
            else:
                c.execute("SELECT state FROM grape_t_cloud_sandboxes WHERE id=?", (_rid,))
                _after = c.fetchone()
                out["sandbox_state"] = str((_after[0] if _after else _state) or "")
        if _tid:
            c.execute("SELECT status FROM agent_tasks WHERE id=? LIMIT 1", (_tid,))
            _trow = c.fetchone()
            _tstate = str((_trow[0] if _trow else "") or "")
            if _tstate in DESYNC_TASK_STATES:
                _txt = (f"admin killed sandbox {sid} (reason={_reason}"
                        + (f", actor={_actor}" if _actor else "") + ")")
                _ph = ",".join(["?"] * len(DESYNC_TASK_STATES))
                c.execute(
                    "UPDATE agent_tasks SET status='failed', exit_code=-1, "
                    "completed_at=?, errors=?, result_text=? "
                    f"WHERE id=? AND status IN ({_ph})",
                    (_now, _txt[:2000], _txt[:2000], _tid)
                    + tuple(sorted(DESYNC_TASK_STATES)))
                _task_applied = int(getattr(c, "rowcount", 0) or 0) > 0
                out["task_converged"] = _task_applied
                _applied = _applied or _task_applied
                if _task_applied:
                    _tstate = "failed"
                else:
                    c.execute("SELECT status FROM agent_tasks WHERE id=?", (_tid,))
                    _tafter = c.fetchone()
                    _tstate = str((_tafter[0] if _tafter else "") or "")
            out["task_state"] = _tstate
        out["applied"] = _applied
        out["already"] = not _applied
    if _applied:
        log.info(f"converge_admin_sandbox_kill: applied sandbox={sid} "
                 f"reason={_reason} actor={_actor or '-'} "
                 f"sandbox_state={out['sandbox_state']} task_state={out['task_state']}")
    else:
        log.info(f"converge_admin_sandbox_kill: already sandbox={sid} "
                 f"sandbox_state={out['sandbox_state']} task_state={out['task_state']}")
    return out


def list_runtime_uid_rows() -> list[tuple]:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, credential_id, name, scope, owner_id, host_name, engine_uid "
                  "FROM agent_runtimes ORDER BY id")
        return [tuple(r) for r in c.fetchall()]


def set_runtime_engine_uid(runtime_id: int, engine_uid: str | None) -> int:
    val = engine_uid or None
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE agent_runtimes SET engine_uid=%s WHERE id=%s", (val, runtime_id))
        return int(c.rowcount or 0)


def list_runtime_name_rows() -> list[tuple]:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, COALESCE(display_name, name), name FROM agent_runtimes ORDER BY id")
        return [tuple(r) for r in c.fetchall()]


def list_runtime_id_uid_rows() -> list[tuple]:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, engine_uid FROM agent_runtimes ORDER BY id")
        return [tuple(r) for r in c.fetchall()]


def runtime_cred_rows_by_engine_uids(engine_uids) -> list[tuple]:
    keys = [str(u) for u in (engine_uids or []) if u]
    if not keys:
        return []
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("runtime") as c:
        c.execute(f"SELECT engine_uid, id, credential_id FROM agent_runtimes "
                  f"WHERE engine_uid IN ({ph})", tuple(keys))
        return [tuple(r) for r in c.fetchall()]


def rename_runtime_engine_uid(old_uid: str, new_uid: str, cursor: Any = None) -> int:
    if cursor is not None:
        cursor.execute("UPDATE agent_runtimes SET engine_uid=? WHERE engine_uid=?",
                       (new_uid, old_uid))
        return int(cursor.rowcount or 0)
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE agent_runtimes SET engine_uid=%s WHERE engine_uid=%s", (new_uid, old_uid))
        return int(c.rowcount or 0)


def runtime_rebase_row(runtime_id: int, cursor: Any = None) -> tuple:
    sql = ("SELECT credential_id, name, scope, owner_id, host_name, engine_uid "
           "FROM agent_runtimes WHERE id=")
    if cursor is not None:
        row = cursor.execute(sql + "?", (runtime_id,)).fetchone()
        return tuple(row) if row else ()
    with db_registry.cursor("runtime") as c:
        c.execute(sql + "%s", (runtime_id,))
        row = c.fetchone()
        return tuple(row) if row else ()


def runtime_uid_of(runtime_id: int) -> str:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT COALESCE(engine_uid,'') FROM agent_runtimes WHERE id=%s", (runtime_id,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def engine_provider_template(runtime_id: int) -> tuple:
    try:
        _rid = int(runtime_id or 0)
    except (TypeError, ValueError):
        return ("", "", "")
    if _rid <= 0:
        return ("", "", "")
    try:
        with db_registry.cursor("runtime") as c:
            try:
                c.execute("SELECT COALESCE(provider_id,''), COALESCE(engine_type,''), "
                          "COALESCE(template_id,'') FROM agent_runtimes WHERE id=%s", (_rid,))
                row = c.fetchone()
            except Exception:
                row = None
            if not row:
                return ("", "", "")
            return (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""))
    except Exception as e:
        log.warning(f"engine_provider_template probe failed (runtime={_rid}): {e}")
        return ("", "", "")


def task_stats(repo_key: str, since: str | None = None) -> dict[str, Any]:
    sql = ("SELECT status, COUNT(*) AS n FROM agent_tasks WHERE repo_key=%s")
    args: list[Any] = [repo_key]
    if since:
        sql += " AND created_at >= %s"
        args.append(since)
    sql += " GROUP BY status"
    with db_registry.cursor("runtime") as c:
        c.execute(sql, tuple(args))
        return {row["status"]: row["n"] for row in _rows(c)}


def mark_task_llm_blocked(task_id: str, *, reason: str, message: str,
                          hint: str = "", source: str = "",
                          engine_type: str = "", mode: str = "") -> str:
    import json as _json
    from datetime import datetime as _dt, timezone as _tz
    from src.kernel.session_manager import db_lock as _db_lock, db as _db
    _err = {
        "error_code": "LLM_NOT_CONFIGURED",
        "blocked": True,
        "message": str(message or "")[:500],
        "blocked_reason": {
            "schema": "grape.blocked_reason.v1",
            "kind": "missing_config",
            "error_code": "LLM_NOT_CONFIGURED",
            "reason": str(reason or "no_user_credential"),
            "source": str(source or ""),
            "mode": str(mode or "user"),
            "engine_type": str(engine_type or ""),
            "retryable": True,
            "auto_recover": True,
            "action": "queue_wait",
            "message": str(message or "")[:500],
            "fix_hint": str(hint or "")[:500],
            "detected_at": _dt.now(_tz.utc).isoformat(),
        },
    }
    with _db_lock:
        c = _db.cursor()
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (str(task_id),))
        row = c.fetchone()
        if not row:
            return "failed"
        raw = row[0]
        try:
            errs = _json.loads(raw) if isinstance(raw, str) and raw.strip() else []
            if not isinstance(errs, list):
                errs = []
        except Exception:
            errs = []
        for e in errs:
            if isinstance(e, dict) and e.get("error_code") == "LLM_NOT_CONFIGURED":
                if (e.get("blocked_reason") or {}).get("reason") == _err["blocked_reason"]["reason"]:
                    return "present"
        out, replaced = [], False
        for e in errs:
            if isinstance(e, dict) and e.get("error_code") == "LLM_NOT_CONFIGURED":
                out.append(_err); replaced = True
            else:
                out.append(e)
        if not replaced:
            out.append(_err)
        if len(out) > 5:
            out = out[:1] + out[1:][-4:]
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                  (_json.dumps(out, ensure_ascii=False), str(task_id)))
        _db.commit()
    return "updated" if replaced else "appended"


def append_task_message(task_id: str, actor: str, content: str,
                        msg_type: str = "message", idempotency_key: str = "") -> dict[str, Any]:
    with db_registry.domain_lock("runtime"):
        with db_registry.cursor("runtime") as c:
            c.execute("SELECT id FROM task_messages WHERE task_id=%s AND actor=%s "
                      "AND type=%s AND content=%s LIMIT 1",
                      (task_id, actor, msg_type, content))
            hit = c.fetchone()
            if hit:
                return {"ok": True, "deduped": True, "id": hit[0]}
            c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM task_messages WHERE task_id=%s", (task_id,))
            row = c.fetchone()
            seq = (row[0] if row else 1) or 1
            c.execute("INSERT INTO task_messages (task_id, seq, type, content, actor) "
                      "VALUES (%s,%s,%s,%s,%s)",
                      (task_id, seq, msg_type, content, actor))
            return {"ok": True, "deduped": False, "id": getattr(c, "lastrowid", None), "seq": seq}


_CRED_COLS = ("id", "name", "device_name", "scope", "owner_id", "owner_name",
              "status", "last_seen_at", "last_ip", "repo_key", "org_id", "spec",
              "cred_type", "platform", "max_concurrent")


def credential_ids_any() -> list[tuple]:
    """凭据 `(id, status)` 窄列读取（任意拓扑）。

    告警收敛等场景只需判"这个设备还存在吗"，不必拉 `list_credential_rows()` 的整行
    （含 `spec` 密文）。列序固定 `(id, status)`。
    """
    with _any_cursor() as c:
        c.execute("SELECT id, status FROM runtime_credentials")
        return [tuple(r) for r in c.fetchall()]


def list_credential_rows() -> list[tuple]:
    cols = ", ".join(_CRED_COLS)
    with _any_cursor() as c:
        c.execute(f"SELECT {cols} FROM runtime_credentials")
        return [tuple(r) for r in c.fetchall()]


def list_credential_reject_states() -> dict[int, dict[str, str]]:
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT id, credential_rejected_at, credential_reject_reason, "
                "credential_state_reset_at FROM runtime_credentials")
            out = {}
            for r in c.fetchall() or []:
                out[int(r[0])] = {
                    "credential_rejected_at": str(r[1] or ""),
                    "credential_reject_reason": str(r[2] or ""),
                    "credential_state_reset_at": str(r[3] or ""),
                }
            return out
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.warning(f"list_credential_reject_states unavailable "
                        f"(schema missing reject-state columns): {e}")
        else:
            log.warning(f"list_credential_reject_states failed: "
                        f"{type(e).__name__}: {e}")
        return {}


def record_credential_reject_state(credential_id: int, reason: str,
                                   *, now_iso: str = "") -> bool:
    try:
        cid = int(credential_id or 0)
    except (TypeError, ValueError):
        return False
    if cid <= 0:
        return False
    from datetime import datetime, timezone

    now = str(now_iso or "").strip() or datetime.now(timezone.utc).isoformat()
    why = str(reason or "rejected")
    _max_chars = _credential_reject_reason_max_chars()
    if _max_chars is not None:
        why = why[:_max_chars]
    try:
        with _any_cursor(write=True) as c:
            c.execute(
                "UPDATE runtime_credentials SET credential_rejected_at=?, "
                "credential_reject_reason=? WHERE id=? AND "
                "(credential_rejected_at IS NULL OR credential_rejected_at='' "
                "OR credential_reject_reason<>?)",
                (now, why, cid, why))
            return True
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.warning(f"record_credential_reject_state skipped "
                        f"(schema missing reject-state columns): cid={cid}: {e}")
        else:
            log.warning(f"record_credential_reject_state failed: cid={cid}: "
                        f"{type(e).__name__}: {e}")
        return False


def reset_credential_reject_state(credential_id: int,
                                  *, now_iso: str = "") -> dict | None:
    try:
        cid = int(credential_id or 0)
    except (TypeError, ValueError):
        return None
    if cid <= 0:
        return None
    from datetime import datetime, timezone

    now = str(now_iso or "").strip() or datetime.now(timezone.utc).isoformat()
    with _any_cursor(write=True) as c:
        row = c.execute(
            "SELECT id, name, status, device_name, cred_type, platform "
            "FROM runtime_credentials WHERE id=?", (cid,)).fetchone()
        if not row:
            return None
        credential_uid = ensure_credential_uid(cid, c)
        c.execute(
            "UPDATE runtime_credentials SET credential_rejected_at='', "
            "credential_reject_reason='', credential_state_reset_at=? WHERE id=?",
            (now, cid))
    return {
        "credential_id": cid,
        "credential_uid": credential_uid,
        "name": row[1] or "",
        "status": row[2] or "",
        "device_name": row[3] or "",
        "cred_type": (row[4] if len(row) > 4 else "") or "",
        "platform": (row[5] if len(row) > 5 else "") or "",
        "credential_rejected_at": "",
        "credential_reject_reason": "",
        "credential_state_reset_at": now,
    }


def list_user_credential_rows(owner_name: str) -> list[tuple]:
    owner = str(owner_name or "").strip()
    if not owner:
        return []
    cols = ", ".join(_CRED_COLS)
    with _any_cursor() as c:
        c.execute(f"SELECT {cols} FROM runtime_credentials "
                  "WHERE scope='user' AND owner_name=?", (owner,))
        return [tuple(r) for r in c.fetchall()]


def latest_task_for_event(event_seq: int) -> tuple | None:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, status, runtime_id, exit_code, started_at, completed_at, "
                  "result_text, skill FROM agent_tasks WHERE event_seq=%s "
                  "ORDER BY created_at DESC LIMIT 1", (event_seq,))
        row = c.fetchone()
        return tuple(row) if row else None


def latest_task_id_for_event(event_seq) -> str:
    """事件最近一条任务的 task id（跨域只读口，供互斥提示用）；无则空串。"""
    try:
        _seq = int(event_seq or 0)
    except (TypeError, ValueError):
        return ""
    if _seq <= 0:
        return ""
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT id FROM agent_tasks WHERE event_seq=? "
                "ORDER BY created_at DESC LIMIT 1", (_seq,))
            row = c.fetchone()
        return str(row[0] or "") if row else ""
    except Exception as e:  # noqa: BLE001 - 提示读取失败不阻断互斥判定
        log.warning(f"latest_task_id_for_event failed seq={_seq}: {e}")
        return ""


def task_brief(task_id: int) -> tuple | None:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT event_seq, agent_type, skill, runtime_id, repo_key "
                  "FROM agent_tasks WHERE id=%s LIMIT 1", (task_id,))
        row = c.fetchone()
        return tuple(row) if row else None


def task_workspace_brief(task_id: str, repo_key: str = "") -> dict[str, Any] | None:
    from src.kernel.repo_key import repo_key_casefold

    with _any_cursor() as c:
        c.execute("SELECT repo_key, issue_id, agent_type FROM agent_tasks "
                  "WHERE id=? LIMIT 1", (task_id,))
        row = c.fetchone()
    if not row:
        return None
    _rk, _issue_id, _agent = str(row[0] or ""), str(row[1] or ""), str(row[2] or "")
    if repo_key and repo_key_casefold(_rk) != repo_key_casefold(repo_key):
        return None
    from src.domains.runtime.engine.commit_binding import commit_binding_view

    view = commit_binding_view(
        task_id, repo_key=_rk, issue_id=_issue_id, agent_type=_agent)
    view["repo_key"] = _rk
    return view


def issue_brief(repo_key: str, issue_number) -> dict[str, Any] | None:
    num = native_issue_number(issue_number)
    with _any_cursor() as c:
        c.execute(
            "SELECT id, repo_key, issue_number, title, task_description, status, stage, "
            "scene_id, parent_issue_number, vcs_exists, vcs_checked_at FROM issue "
            "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (repo_key, num),
        )
        row = c.fetchone()
    if not row:
        return None
    return {
        "id": int(row[0] or 0),
        "repo_key": str(row[1] or ""),
        "issue_number": native_issue_number(row[2]),
        "title": str(row[3] or ""),
        "task_description": str(row[4] or ""),
        "status": str(row[5] or ""),
        "stage": str(row[6] or ""),
        "scene_id": str(row[7] or ""),
        "parent_issue_number": native_issue_number(row[8]),
        "vcs_exists": bool(row[9]) if row[9] is not None else True,
        "vcs_checked_at": str(row[10] or ""),
    }


def issue_brief_many(repo_key: str, issue_numbers) -> dict[int, dict[str, Any]]:
    nums: list[int] = []
    for n in issue_numbers or ():
        num = native_issue_number(n)
        if num:
            nums.append(int(num))
    if not nums:
        return {}
    nums = sorted(set(nums))
    placeholders = ",".join("?" for _ in nums)
    with _any_cursor() as c:
        c.execute(
            "SELECT id, repo_key, issue_number, title, task_description, status, stage, "
            "scene_id, parent_issue_number, vcs_exists, vcs_checked_at FROM issue "
            f"WHERE repo_key=? AND issue_number IN ({placeholders}) ORDER BY id",
            (repo_key, *nums),
        )
        rows = c.fetchall()
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        num = int(native_issue_number(row[2]) or 0)
        if not num:
            continue
        out[num] = {
            "id": int(row[0] or 0),
            "repo_key": str(row[1] or ""),
            "issue_number": num,
            "title": str(row[3] or ""),
            "task_description": str(row[4] or ""),
            "status": str(row[5] or ""),
            "stage": str(row[6] or ""),
            "scene_id": str(row[7] or ""),
            "parent_issue_number": native_issue_number(row[8]),
            "vcs_exists": bool(row[9]) if row[9] is not None else True,
            "vcs_checked_at": str(row[10] or ""),
        }
    return out


def recent_issues(repo_key: str, limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit or 100), 500))
    with _any_cursor() as c:
        c.execute(
            "SELECT issue_number, title, task_description, status, stage, created_at "
            "FROM issue WHERE repo_key=? ORDER BY issue_number DESC LIMIT ?",
            (repo_key, limit),
        )
        rows = c.fetchall()
    return [
        {
            "issue_number": native_issue_number(r[0]),
            "title": str(r[1] or ""),
            "description": str(r[2] or ""),
            "status": str(r[3] or ""),
            "stage": str(r[4] or ""),
            "created_at": str(r[5] or ""),
        }
        for r in rows
    ]


def latest_task_status(repo_key: str, issue_id: str) -> str:
    with _any_cursor() as c:
        c.execute(
            "SELECT status FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, str(issue_id)),
        )
        row = c.fetchone()
    return str(row[0] or "") if row else ""


def has_completed_task(repo_key: str, issue_id: str, agent_type: str) -> bool:
    with _any_cursor() as c:
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND agent_type=? AND status='completed' LIMIT 1",
            (repo_key, str(issue_id), str(agent_type)),
        )
        return c.fetchone() is not None


def latest_agent_task_status(repo_key: str, issue_id: str, agent_type: str) -> str:
    with _any_cursor() as c:
        c.execute(
            "SELECT status FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND agent_type=? ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, str(issue_id), str(agent_type)),
        )
        row = c.fetchone()
    return str(row[0] or "") if row else ""


def latest_task_result(repo_key: str, issue_id: str) -> str:
    with _any_cursor() as c:
        c.execute(
            "SELECT result_text FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, str(issue_id)),
        )
        row = c.fetchone()
    return str(row[0] or "") if row else ""


def latest_task_meta(repo_key: str, issue_id: str) -> dict[str, Any]:
    with _any_cursor() as c:
        c.execute(
            "SELECT status, agent_type, event_seq, completed_at, created_at "
            "FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, str(issue_id)),
        )
        row = c.fetchone()
    if not row:
        return {}
    return {"status": str(row[0] or ""), "agent_type": str(row[1] or ""),
            "event_seq": int(row[2] or 0), "completed_at": str(row[3] or ""),
            "created_at": str(row[4] or "")}


def latest_event_brief(repo_key: str, issue_id: str) -> dict[str, Any] | None:
    from src.domains.runtime.pipeline_status import SYSTEM_TRACE_EVENT_TYPES
    _trace = tuple(SYSTEM_TRACE_EVENT_TYPES)
    _trace_ph = ",".join("?" for _ in _trace)
    with _any_cursor() as c:
        c.execute(
            "SELECT seq, event_type, status, result FROM events "
            "WHERE repo_key=? AND issue_id=? "
            f"AND event_type NOT IN ({_trace_ph}) "
            "ORDER BY seq DESC LIMIT 1",
            (repo_key, str(issue_id), *_trace),
        )
        row = c.fetchone()
    if not row:
        return None
    return {
        "seq": int(row[0] or 0),
        "event_type": str(row[1] or ""),
        "status": str(row[2] or ""),
        "result": str(row[3] or ""),
    }


def event_payload(seq: int) -> dict[str, Any] | None:
    with _any_cursor() as c:
        c.execute("SELECT payload FROM events WHERE seq=? LIMIT 1", (int(seq),))
        row = c.fetchone()
    if not row or not row[0]:
        return None
    try:
        data = json.loads(row[0])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def event_routing_payload(seq: int) -> dict[str, Any] | None:
    row = read_one_any("event_routing_payload", (int(seq),))
    if not row:
        return None
    repo_key, issue_id, payload_raw = row[0] or "", row[1] or "", row[2] or ""
    payload = None
    if payload_raw:
        try:
            _parsed = json.loads(payload_raw)
        except Exception:
            _parsed = None
        payload = _parsed if isinstance(_parsed, dict) else None
    return {"repo_key": str(repo_key), "issue_id": str(issue_id), "payload": payload}


def has_inflight_repo(repo_key: str) -> bool:
    with _any_cursor() as c:
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? "
            "AND status IN ('queued','dispatched','running','pending_self_report') LIMIT 1",
            (repo_key,),
        )
        return bool(c.fetchone())


def has_inflight(repo_key: str, issue_id: str) -> bool:
    with _any_cursor() as c:
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND status IN ('pending','queued','dispatched','running') LIMIT 1",
            (repo_key, str(issue_id)),
        )
        if c.fetchone():
            return True
        c.execute(
            "SELECT 1 FROM events WHERE repo_key=? AND issue_id=? "
            "AND status IN ('queued','running') LIMIT 1",
            (repo_key, str(issue_id)),
        )
        return bool(c.fetchone())


def cancel_inflight_tasks(repo_key: str, issue_id: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute(
            "UPDATE agent_tasks SET status='cancelled' WHERE repo_key=? AND issue_id=? "
            "AND status IN ('queued','dispatched','running')",
            (repo_key, str(issue_id)),
        )
        return int(c.rowcount or 0)


def inflight_tasks(repo_key: str, issue_id: str) -> list[tuple]:
    with _any_cursor() as c:
        c.execute(
            "SELECT id, event_seq FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND status IN ('queued','dispatched','running')",
            (repo_key, str(issue_id)),
        )
        return [tuple(r) for r in c.fetchall()]


def clear_event_active_guard(repo_key: str, issue_id: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute(
            "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=?",
            (repo_key, str(issue_id)),
        )
        return int(c.rowcount or 0)

_SKILL_RELATED_POOL_SIZE = 300

_SKILL_DETAIL_COLS = ("id", "skill_name", "display_name", "description", "agent_type",
                      "skill_path", "file_path", "scope", "owner_id", "content_hash")


def get_skill_by_id(skill_id: int) -> dict[str, Any] | None:
    if not skill_id:
        return None
    cols = ", ".join(_SKILL_DETAIL_COLS)
    with db_registry.cursor("runtime") as c:
        c.execute(f"SELECT {cols} FROM skill WHERE id=%s AND is_active=1", (int(skill_id),))
        row = c.fetchone()
        if not row:
            return None
        return {
            "id": row[0], "skill_name": row[1], "display_name": row[2] or row[1],
            "description": row[3] or "", "agent_type": row[4] or "",
            "skill_path": row[5] or row[1], "file_path": row[6] or "",
            "scope": row[7] or "official", "owner_id": row[8] or "",
            "content_hash": row[9] or "",
        }


def get_skill_content_hash(skill_name: str, scope: str = "official") -> tuple[int, str, str]:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, content_hash, file_path FROM skill "
                  "WHERE skill_name=%s AND scope=%s LIMIT 1", (skill_name, scope))
        row = c.fetchone()
        if not row:
            return (0, "", "")
        return (row[0], row[1] or "", row[2] or "")


def count_skills(active_only: bool = True) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT COUNT(*) FROM skill" + (" WHERE is_active=1" if active_only else ""))
        return int(c.fetchone()[0])


def aggregate_counts() -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    with db_registry.cursor("runtime") as c:
        for key, table in (("events_by_status", "events"),
                           ("tasks_by_status", "agent_tasks"),
                           ("runtimes_by_status", "agent_runtimes")):
            try:
                c.execute(f"SELECT status, COUNT(*) FROM {table} GROUP BY status")
                out[key] = {(r[0] or ""): r[1] for r in c.fetchall()}
            except Exception:
                out[key] = {}
    return out


_REPO_CRED_COLS = ("id", "repo_key", "cred_type", "value", "updated_at")


def list_repo_credentials(repo_key: str = "") -> list[tuple]:
    from src.domains.insight import public as _insight_cred

    return _insight_cred.list_repo_credential_rows(repo_key)


_EC_COLS = ("id", "runtime_id", "tag", "max_concurrent", "priority", "enabled",
            "created_at", "updated_at")
_ASK_COLS = ("id", "scope", "repo_key", "agent_type", "issue_num", "file_path", "status",
             "source_seq", "created_by", "created_at", "obs_key", "content_hash", "updated_at",
             "source", "archived", "description", "name", "org_id")


def has_engine_capability(runtime_id: int) -> bool:
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1", (int(runtime_id),))
        return c.fetchone() is not None


def list_engine_capabilities(runtime_id: int, enabled_only: bool = False) -> list[tuple]:
    sql = "SELECT id, tag, priority, enabled FROM engine_capabilities WHERE runtime_id=?"
    if enabled_only:
        sql += " AND enabled=1"
    sql += " ORDER BY tag"
    with _any_cursor() as c:
        c.execute(sql, (int(runtime_id),))
        return [tuple(r) for r in c.fetchall()]


def list_engine_tags(runtime_id: int, enabled_only: bool = True) -> list[str]:
    return [r[1] for r in list_engine_capabilities(runtime_id, enabled_only)]


_EVENT_COLS = {
    "seq", "repo_key", "issue_id", "event_type", "agent_type", "title", "summary", "actor",
    "status", "created_at", "started_at", "completed_at", "runtime", "skill", "exit_code",
    "duration", "entity_type", "org_id", "source", "result", "scene_id", "payload",
    "agent_logs", "structured_output", "idempotency_key", "failure_info", "pr_number",
}


def _check_select(select: str) -> str:
    parts = [p.strip() for p in select.split(",") if p.strip()]
    if not parts:
        raise ValueError("select 不能为空")
    for part in parts:
        upper = part.upper()
        if upper == "COUNT(*)":
            continue
        if upper.startswith("SUM(") and upper.endswith(")"):
            col = part[4:-1].strip()
            if col not in _EVENT_COLS:
                raise ValueError(f"SUM 列 '{col}' 不在 events 允许列表内")
            continue
        if " AS " in upper:
            col = part.split(" ", 1)[0].strip()
            if col not in _EVENT_COLS:
                raise ValueError(f"列 '{col}' 不在 events 允许列表内")
            continue
        if part not in _EVENT_COLS:
            raise ValueError(f"列 '{part}' 不在 events 允许列表内")
    return select


def _check_where(where: str) -> None:
    low = where.lower()
    for bad in (";", "--", "/*", "*/"):
        if bad in where:
            raise ValueError("where 片段不得包含分号或注释")
    if " from " in low or " join " in low:
        raise ValueError("where 片段不得包含子查询表引用")


def query_events(select: str, where: str = "", params: tuple = (), order_by: str = "",
                 limit: int = 0, offset: int = 0) -> list[tuple]:
    _check_select(select)
    if where:
        _check_where(where)
    sql = f"SELECT {select} FROM events"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit:
        sql += f" LIMIT {int(limit)}"
        if offset:
            sql += f" OFFSET {int(offset)}"
    with db_registry.cursor("runtime") as c:
        c.execute(sql, params)
        return [tuple(r) for r in c.fetchall()]


def group_events(by: str, where: str = "", params: tuple = (),
                 order_by: str = "", limit: int = 0) -> list[tuple]:
    cols = [c.strip() for c in by.split(",") if c.strip()]
    if not cols:
        raise ValueError("by 不能为空")
    for col in cols:
        if col not in _EVENT_COLS:
            raise ValueError(f"分组列 '{col}' 不在 events 允许列表内")
    if where:
        _check_where(where)
    sql = f"SELECT {', '.join(cols)}, COUNT(*) FROM events"
    if where:
        sql += f" WHERE {where}"
    sql += f" GROUP BY {', '.join(cols)}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with db_registry.cursor("runtime") as c:
        c.execute(sql, params)
        return [tuple(r) for r in c.fetchall()]


def count_events(where: str = "", params: tuple = ()) -> int:
    rows = query_events("COUNT(*)", where, params)
    return int(rows[0][0]) if rows else 0


def get_autopilot_execution(exec_id: int) -> tuple | None:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT task_id, findings_json, result, status "
                  "FROM autopilot_executions WHERE id=%s", (int(exec_id),))
        row = c.fetchone()
        return tuple(row) if row else None


def upsert_engine_capability(runtime_id: int, tag: str, priority: int = 50,
                             max_concurrent: int = 1, enabled: int = 1) -> None:
    rid, tg = int(runtime_id), tag
    mc, pri, en = int(max_concurrent), int(priority), int(enabled)
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE engine_capabilities SET max_concurrent=?, priority=?, enabled=?, "
            "updated_at=datetime('now') WHERE runtime_id=? AND tag=?", (mc, pri, en, rid, tg))
        if not int(getattr(cur, "rowcount", 0) or 0):
            c.execute(
                "INSERT INTO engine_capabilities "
                "(runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at) "
                "VALUES (?,?,?,?,?,datetime('now'),datetime('now'))",
                (rid, tg, mc, pri, en))



def update_engine_capability(runtime_id: int, tag: str, priority: int, enabled: int) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE engine_capabilities SET priority=?, enabled=?, updated_at=datetime('now') "
                  "WHERE runtime_id=? AND tag=?",
                  (int(priority), int(enabled), int(runtime_id), tag))
        return int(c.rowcount or 0)


def delete_engine_capability(runtime_id: int, tag: str | None = None) -> int:
    with _any_cursor(write=True) as c:
        if tag:
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag=?",
                      (int(runtime_id), tag))
        else:
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (int(runtime_id),))
        return int(c.rowcount or 0)


def role_tag_domain() -> tuple:
    from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES
    return ("all",) + tuple(sorted(KNOWN_AGENT_ROLES))


def role_caps_inventory(runtime_ids: list | None = None) -> dict:
    domain = list(role_tag_domain())
    in_tags = ",".join("?" * len(domain))
    sql = ("SELECT runtime_id, COUNT(*), SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END) "
           f"FROM engine_capabilities WHERE tag IN ({in_tags})")
    params: list = list(domain)
    if runtime_ids is not None:
        ids = [int(i) for i in runtime_ids if i]
        if not ids:
            return {}
        sql += f" AND runtime_id IN ({','.join('?' * len(ids))})"
        params.extend(ids)
    sql += " GROUP BY runtime_id"
    from src.kernel.otel import feature_span
    _n_ids = 0 if runtime_ids is None else len(runtime_ids)
    with feature_span("runtime.role_caps_inventory", {"runtimes": _n_ids}), _any_cursor() as c:
        rows = c.execute(sql, tuple(params)).fetchall()
    out: dict = {}
    for r in rows or []:
        try:
            out[int(r[0])] = {"total": int(r[1] or 0), "enabled": int(r[2] or 0)}
        except Exception as e:
            log.warning(f"role_caps_inventory: skipping malformed row (runtime_id={r[0]!r}): {e}")
            continue
    return out


def engine_cap_tag_exists(runtime_id, tag: str) -> bool:
    with _any_cursor() as c:
        row = c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND tag=? LIMIT 1",
                        (int(runtime_id or 0), str(tag))).fetchone()
    return bool(row)


def removing_leaves_no_role(runtime_id: int, tag: str) -> bool:
    from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES

    _tag = (tag or "").strip().lower()
    with _any_cursor() as c:
        rows = c.execute(
            "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1",
            (int(runtime_id),)).fetchall()
    remaining = []
    for (t,) in rows:
        _t = str(t or "").strip().lower()
        if not _t:
            continue
        if _t == _tag:
            continue
        if _t == "all" or _t in KNOWN_AGENT_ROLES:
            remaining.append(_t)
    return not remaining


def acquire_channel_lease(lease_key: str, token: str, owner: str = "",
                        ttl_seconds: int = 60) -> bool:
    from src.domains.mgmt import public as _mgmt_lease

    return bool(_mgmt_lease.acquire_channel_lease(lease_key, token, owner, ttl_seconds))


def release_channel_lease(lease_key: str, token: str) -> bool:
    from src.domains.mgmt import public as _mgmt_lease

    return bool(_mgmt_lease.release_channel_lease(lease_key, token))


def heartbeat_instance(instance_id: str, hostname: str = "", ip: str = "",
                       im_enabled: int = 1) -> None:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT INTO grape_im_instance "
                  "(instance_id, hostname, ip, joined_at, last_heartbeat, im_enabled) "
                  "VALUES (%s, %s, %s, %s, %s, %s) "
                  "ON DUPLICATE KEY UPDATE hostname=VALUES(hostname), ip=VALUES(ip), "
                  "last_heartbeat=VALUES(last_heartbeat), im_enabled=VALUES(im_enabled)",
                  (instance_id, hostname, ip, now, now, int(im_enabled)))


def list_active_instances(timeout_s: float = 45.0) -> list[str]:
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=float(timeout_s))).strftime("%Y-%m-%d %H:%M:%S")
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT instance_id FROM grape_im_instance "
                  "WHERE last_heartbeat >= %s AND im_enabled=1 ORDER BY instance_id", (cutoff,))
        return [r[0] for r in c.fetchall()]


def release_all_leases(pairs: list[tuple[str, str]]) -> int:
    released = 0
    for lease_key, token in pairs or []:
        if release_channel_lease(lease_key, token):
            released += 1
    return released


def renew_channel_lease(lease_key: str, token: str, owner: str = "", ttl_seconds: int = 60,
                        expected_token: str | None = None) -> bool:
    from datetime import datetime, timedelta, timezone

    from src.domains.mgmt import public as _mgmt_lease

    return bool(_mgmt_lease.renew_channel_lease(lease_key, token, owner, ttl_seconds,
                                                expected_token))



_USER_PURGE_PLAN: tuple[tuple[str, str], ...] = (
    ("agent_tasks", "user_purge_agent_tasks"),
    ("chat_agent_session", "user_purge_chat_agent_session"),
    ("chat_conversations", "user_purge_chat_conversations"),
    ("issue", "user_purge_issue"),
)


def purge_user_rows(user_id: str, cursor: Any = None) -> dict[str, int]:
    uid = str(user_id)
    out: dict[str, int] = {}

    def _run(c: Any) -> None:
        for table, name in _USER_PURGE_PLAN:
            c.execute(_any_sql(name), (uid,))
            out[table] = int(getattr(c, "rowcount", 0) or 0)

    if db_registry.uses_own_dsn("runtime"):
        with _any_tx() as c:
            _run(c)
        return out
    if cursor is not None:
        _run(cursor)
        return out
    with _any_cursor(write=True) as c:
        _run(c)
    return out


def delete_chat_conversations(im_channel_id: str = "") -> int:
    if not im_channel_id:
        return 0
    with db_registry.cursor("runtime") as c:
        c.execute("DELETE FROM chat_conversations WHERE im_channel_id=%s", (im_channel_id,))
        return int(c.rowcount or 0)


def delete_vod_conversations(agent_session_ids: list[str] | None = None,
                             repo_key: str = "") -> int:
    with db_registry.cursor("runtime") as c:
        if agent_session_ids:
            ids = [str(i) for i in agent_session_ids if str(i)]
            if not ids:
                return 0
            ph = ",".join(["%s"] * len(ids))
            c.execute(f"DELETE FROM vod_conversations WHERE agent_session_id IN ({ph})", tuple(ids))
        elif repo_key:
            c.execute("DELETE FROM vod_conversations WHERE agent_session_id IN "
                      "(SELECT id FROM devops_agent_session WHERE repo_key=%s AND agent_type='vod')",
                      (repo_key,))
        else:
            return 0
        return int(c.rowcount or 0)


def detach_agent_sessions(runtime_ids: list[int] | None = None) -> int:
    rids = [int(r) for r in (runtime_ids or [])]
    if not rids:
        return 0
    ph = ",".join(["%s"] * len(rids))
    with db_registry.cursor("runtime") as c:
        c.execute(f"UPDATE devops_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                  tuple(rids))
        return int(c.rowcount or 0)


def clear_agent_session_runtime(repo_key: str, agent_type: str) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE devops_agent_session SET runtime_session_id='' "
                  "WHERE repo_key=%s AND agent_type=%s", (repo_key, agent_type))
        return int(c.rowcount or 0)


def stamp_task_traces(pairs: list[tuple]) -> int:
    if not pairs:
        return 0
    done = 0
    with db_registry.cursor("runtime") as c:
        for tid, tid_trace, ptrace in pairs:
            try:
                c.execute("UPDATE agent_tasks SET trace_id=%s, pipeline_trace_id=%s WHERE id=%s",
                          (tid_trace, ptrace, str(tid)))
                done += int(c.rowcount or 0)
            except Exception as _e:
                log.debug(f"src/domains/runtime/public/__init__.py best-effort skipped: {_e}")
                continue
    return done



def mark_detach_rebound(scene_row_id: int, node_tag: str, rebound_at: str) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE scene_engine_detach_log SET rebound_at=%s "
                  "WHERE scene_row_id=%s AND node_tag=%s "
                  "AND (rebound_at='' OR rebound_at IS NULL)",
                  (rebound_at, int(scene_row_id), node_tag))
        return int(c.rowcount or 0)


def delete_autopilot_executions(task_id: int) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("DELETE FROM autopilot_executions WHERE task_id=%s", (int(task_id),))
        return int(c.rowcount or 0)


def set_autopilot_findings(exec_id: int, findings_json: str) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE autopilot_executions SET findings_json=%s WHERE id=%s",
                  (findings_json, int(exec_id)))
        return int(c.rowcount or 0)


def set_repo_im_notifications(auto_impl_enabled: int, notify_enabled: int) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE repo_im_group_binding SET auto_impl_enabled=?, notify_enabled=?",
                  (int(auto_impl_enabled), int(notify_enabled)))
        return int(c.rowcount or 0)


def notify_repo_group(repo_key: str, kind: str, text: str, **kwargs):
    from src.domains.runtime.im.notify import notify_repo_group as _impl
    return _impl(repo_key, kind, text, **kwargs)


_ACTION_FILTER_WRITABLE = {"allow", "actor", "require_changes", "block_changes",
                           "handle_side_effect", "priority", "enabled"}


def add_event_action_filter(fields: dict[str, Any], created_at: str) -> int:
    from src.domains.mgmt import public as _mgmt_af

    payload = dict(fields or {})
    payload["updated_at"] = created_at
    return int(_mgmt_af.add_event_action_filter_row(payload, created_at))


def update_event_action_filter(rule_id: int, fields: dict[str, Any], updated_at: str) -> int:
    unknown = [k for k in fields if k not in _ACTION_FILTER_WRITABLE]
    if unknown:
        raise ValueError(f"column(s) {unknown} not writable through runtime lib")
    from src.domains.mgmt import public as _mgmt_af

    data = {k: v for k, v in fields.items() if k in _ACTION_FILTER_WRITABLE}
    return int(_mgmt_af.update_event_action_filter_row(rule_id, data, updated_at))


def delete_event_action_filter(rule_id: int) -> int:
    from src.domains.mgmt import public as _mgmt_af

    return int(_mgmt_af.delete_event_action_filter_row(rule_id))



def update_skill_content(skill_id: int, content_hash: str, file_path: str = "") -> int:
    with db_registry.cursor("runtime") as c:
        if file_path:
            c.execute("UPDATE skill SET content_hash=%s, file_path=%s WHERE id=%s",
                      (content_hash, file_path, int(skill_id)))
        else:
            c.execute("UPDATE skill SET content_hash=%s WHERE id=%s",
                      (content_hash, int(skill_id)))
        return int(c.rowcount or 0)


def update_skill_obs(skill_id: int, object_key: str, display_name: str, agent_type: str,
                     description: str, category_id: str, updated_by: str,
                     content_hash: str) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE skill SET file_path=%s, display_name=%s, agent_type=%s, "
                  "description=%s, category_id=%s, updated_by=%s, is_active=1, "
                  "content_hash=%s, updated_at=NOW() WHERE id=%s",
                  (object_key, display_name, agent_type, description, category_id,
                   updated_by, content_hash, int(skill_id)))
        return int(c.rowcount or 0)


def update_skill_category_tags(skill_id: int, cat_l1_id: int = 0, cat_l2_id: int = 0,
                               tags: str = "") -> int:
    return exec_any("skill_category_tags_update",
                    (int(cat_l1_id or 0), int(cat_l2_id or 0), tags or "",
                     int(skill_id)))


def insert_skill(skill_name: str, display_name: str, description: str, agent_type: str,
                 file_path: str, scope: str, owner_id: str, created_by: str,
                 updated_by: str, category_id: str = "", content_hash: str = "") -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT INTO skill (skill_name, display_name, description, agent_type, "
                  "file_path, scope, owner_id, created_by, updated_by, is_active, "
                  "category_id, content_hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s)",
                  (skill_name, display_name, description, agent_type, file_path, scope,
                   owner_id, created_by, updated_by, category_id, content_hash))
        return int(c.lastrowid or 0)


def create_skill_row(skill_name: str, description: str, agent_type: str, scope: str,
                     owner_id: str, created_by: str) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT IGNORE INTO skill (skill_name, display_name, description, agent_type, "
                  "skill_path, scope, owner_id, created_by, updated_by) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (skill_name, skill_name, description, agent_type, skill_name, scope,
                   owner_id, created_by, created_by))
        return int(c.rowcount or 0)


def delete_skill_row(skill_name: str, scope: str, owner_id: str) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("DELETE FROM skill WHERE skill_name=%s AND scope=%s AND owner_id=%s",
                  (skill_name, scope, owner_id))
        return int(c.rowcount or 0)


def delete_skill_by_id(skill_id: int) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("DELETE FROM skill WHERE id=%s", (int(skill_id),))
        return int(c.rowcount or 0)


def adjust_skill_like_count(skill_id: int, delta: int) -> int:
    op = "+" if int(delta) >= 0 else "-"
    with db_registry.cursor("runtime") as c:
        c.execute(f"UPDATE skill SET like_count=like_count{op}1 WHERE id=%s", (int(skill_id),))
        return int(c.rowcount or 0)



def insert_runtime_credential(token_hash: str, name: str, scope: str, owner_id: str,
                              owner_name: str, repo_key: str, org_id: str,
                              cred_type: str = "worker", platform: str = "",
                              credential_uid: str = "",
                              max_concurrent: int = 0) -> dict[str, Any]:
    """新建 runtime 凭据。名称全局唯一：撞唯一约束时返回 duplicate（**不抛异常**），
    调用方据此回 400 —— 若这里抛异常，意图会被当成可重试失败而无限重放。

    org_id 归一（D105 第三批后 TEXT 列）：org_id 列已 TEXT 化（''=未归属哨兵，
    db_setup 幂等补列 + 迁移 2026111700xx 同形）。「个人设备/未归属组织」空串直存
    ''；uuid/组织 id 字符串原样存。**不再 int() 强转**——旧 int 列时代空串写 int 会
    1366 才做的 0 归一，在 TEXT 列上会产出 '0' 脏值：可见性过滤按新口径
    （org_id in ('', <org uuid>)）比对时 '0' 永不匹配 → 个人组织下 global 凭据
    全部不可见（s3/s4 生成后页面消失的实测根因）。历史 '0' 行由调用方可见性
    过滤按哨兵兼容（见 settings 列表端点），本函数不再制造新脏值。
    """
    _org_val = str(org_id).strip() if str(org_id if org_id is not None else "").strip() not in ("", "None") else ""
    with _any_cursor(write=True) as c:
        try:
            _rc_cols = ["token_hash", "name", "scope", "owner_id", "owner_name", "repo_key", "org_id"]
            _rc_vals = [token_hash, name, scope, owner_id, owner_name, repo_key, _org_val]
            for _col, _val in (("status", "active"),
                               ("cred_type", cred_type or "worker"), ("platform", platform or ""),
                               ("credential_uid", credential_uid or "")):
                _rc_cols.append(_col)
                _rc_vals.append(_val)
            # Issue #6734：worker 总并发上限；仅显式配置（>0）才写，缺列老库不受影响。
            try:
                _mc_val = int(max_concurrent or 0)
            except (TypeError, ValueError):
                _mc_val = 0
            if _mc_val > 0:
                _rc_cols.append("max_concurrent")
                _rc_vals.append(_mc_val)
            c.execute(f"INSERT INTO runtime_credentials ({', '.join(_rc_cols)}) "
                      f"VALUES ({','.join('?' * len(_rc_cols))})",
                      tuple(_rc_vals))
            return {"action": "inserted", "id": int(c.lastrowid or 0)}
        except Exception as exc:
            from src.kernel.db_errors import duplicate_key
            if duplicate_key(exc):
                return {"action": "duplicate", "id": 0}
            raise


def credential_usage_log_insert_many(rows: list) -> None:
    if not rows:
        return
    with _any_cursor(write=True) as c:
        c.executemany(
            "INSERT INTO grape_t_credential_usage_log (id, credential_id, credential_kind, "
            "user_id, repo_key, initiating_actor_id, executor_context, operation, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)", rows)


def credential_usage_log_prune(cutoff: str, batch: int = 500) -> int:
    total = 0
    with _any_cursor(write=True) as c:
        while True:
            c.execute(
                "SELECT id FROM grape_t_credential_usage_log WHERE created_at < ? LIMIT ?",
                (cutoff, batch))
            ids = [r[0] for r in (c.fetchall() or [])]
            if not ids:
                break
            placeholders = ",".join("?" for _ in ids)
            c.execute(
                f"DELETE FROM grape_t_credential_usage_log WHERE id IN ({placeholders})",
                ids)
            n = int(getattr(c, "rowcount", 0) or 0)
            total += n
            if n < batch:
                break
    return total


def rename_runtime_credential(cid: str, name: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET name=? WHERE id=? AND status='active'",
                  (name, str(cid)))
        return int(c.rowcount or 0)


def set_runtime_credential_max_concurrent(cid: str, max_concurrent: int) -> int:
    """设置 worker（凭据）总并发上限（Issue #6734，仅 active 行），返回受影响行数。

    ``0`` = 不限额；``>=1`` = 同凭据下全部引擎 active 合计上限。
    """
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET max_concurrent=? "
                  "WHERE id=? AND status='active'", (int(max_concurrent), str(cid)))
        return int(c.rowcount or 0)


def set_runtime_credential_scope(cid: str, scope: str, repo_key: str, owner_id: str,
                                 org_id: str) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE runtime_credentials SET scope=%s, repo_key=%s, owner_id=%s, org_id=%s "
                  "WHERE id=%s", (scope, repo_key, owner_id, org_id, str(cid)))
        return int(c.rowcount or 0)


def delete_runtime_credential(cid: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id=?", (str(cid),))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (str(cid),))
        return int(c.rowcount or 0)


def runtime_credential_revoke_snapshot(cid: Any) -> dict[str, str] | None:
    """吊销删行前的墓碑快照（token hash 族 + 设备/归属/租户可见性维度）。

    调用方必须在删除前取快照、删除提交后再写墓碑：行已删除时反查不到，而先写墓碑
    会在删行回滚时留下「活跃凭据的墓碑」。行不存在返回 None。
    """
    row = read_one_any("runtime_credential_revoke_fields", (int(cid or 0),))
    if not row:
        return None
    return {
        "token_hash": str(row[0] or ""),
        "name": str(row[1] or ""),
        "device_name": str(row[2] or ""),
        "owner_name": str(row[3] or ""),
        "org_id": str(row[4] or ""),
        "scope": str(row[5] or ""),
        "owner_id": str(row[6] or ""),
        "repo_key": str(row[7] or ""),
    }


def credential_health_rows_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("credential_health_rows")]


def credential_id_by_name_any(name: str) -> str | None:
    _name = name or ""
    if not _name:
        return None
    row = read_one_any("credential_id_by_name", (_name,))
    return str(row[0]) if row else None


def credential_id_by_name_owned_any(name: str, owner_name: str, scope: str = "user") -> str | None:
    _name = name or ""
    _owner = (owner_name or "").strip()
    _scope = (scope or "").strip()
    if not _name or not _owner or not _scope:
        return None
    row = read_one_any("credential_id_by_name_owned", (_name, _owner, _scope))
    return str(row[0]) if row else None


def credential_id_by_uid_any(credential_uid: str) -> int | None:
    _uid = (credential_uid or "").strip()
    if not _uid:
        return None
    row = read_one_any("runtime_credential_id_by_uid", (_uid,))
    return int(row[0]) if row else None


def active_sandbox_credential_ids(owner_name: str, platform: str) -> list[int]:
    _o = (owner_name or "").strip()
    if not _o or not platform:
        return []
    rows = read_all_any("active_sandbox_credentials_by_owner", (_o, platform))
    return [int(r[0]) for r in (rows or [])]


def active_sandbox_credentials_personal(owner_name: str, platform: str) -> list[int]:
    _o = (owner_name or "").strip()
    if not _o or not platform:
        return []
    rows = read_all_any("active_sandbox_credentials_personal", (_o, platform))
    return [int(r[0]) for r in (rows or [])]


def active_sandbox_credentials_repo(owner_name: str, platform: str) -> list[int]:
    _o = (owner_name or "").strip()
    if not _o or not platform:
        return []
    rows = read_all_any("active_sandbox_credentials_repo", (_o, platform))
    return [int(r[0]) for r in (rows or [])]


def runtime_credential_owner_name(credential_id) -> str:
    try:
        row = read_one_any("runtime_credential_owner_by_id", (credential_id,))
    except Exception:
        return ""
    return str(row[0]) if row else ""


def purge_env_credential_any(env_name: str, owner_name: str = "",
                             credential_id=None) -> dict[str, Any]:
    out: dict[str, Any] = {"found": False, "cid": "", "rids": [], "sessions": 0,
                           "caps": 0, "engines": 0, "deleted": 0}
    _owner = (owner_name or "").strip()
    if not _owner:
        return out
    cid = ""
    _cid = str(credential_id).strip() if credential_id is not None else ""
    if _cid and _cid != "0":
        row = read_one_any("runtime_credential_owner_scope_by_id", (_cid,))
        if not row:
            return out
        if str(row[0] or "").strip() != _owner or str(row[1] or "").strip() != "user":
            return out
        cid = _cid
    else:
        cid = credential_id_by_name_owned_any(env_name, _owner, "user") or ""
    if not cid:
        return out
    out["found"] = True
    out["cid"] = cid
    out.update(purge_runtime_credential(cid))
    return out


def upsert_repo_credential(repo_key: str, cred_type: str, value: str,
                           updated_at: str) -> dict[str, Any]:
    from src.domains.insight import public as _insight_cred

    return _insight_cred.upsert_repo_credential_value(repo_key, cred_type, value, updated_at)


def clear_repo_credential(repo_key: str, cred_type: str, updated_at: str) -> int:
    from src.domains.insight import public as _insight_cred

    return _insight_cred.clear_repo_credential_value(repo_key, updated_at, cred_type)


def ensure_device_credential(hostname: str, token_hash: str, last_ip: str) -> dict[str, Any]:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, status FROM runtime_credentials WHERE device_name=%s "
                  "AND scope='global' ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, "
                  "id LIMIT 1", (hostname,))
        row = c.fetchone()
        if row:
            status = row[1] or ""
            if status == "active":
                return {"action": "exists", "id": int(row[0])}
            return {"action": "inactive", "id": int(row[0]), "status": status}
        try:
            c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, status, last_ip) "
                      "VALUES (%s,%s,%s,'global','active',%s)",
                      (token_hash, hostname, hostname, last_ip))
            return {"action": "inserted", "id": int(c.lastrowid or 0)}
        except Exception as exc:
            from src.kernel.db_errors import duplicate_key
            if duplicate_key(exc):
                return {"action": "duplicate", "id": 0}
            raise


def touch_credential_metrics(hostname: str, last_seen_at: str, last_ip: str = "",
                             cpu_percent: float = 0, memory_percent: float = 0,
                             disk_percent: float = 0, tmp_percent: float = 0,
                             bandwidth_percent: float = 0, bandwidth_mbps: float = 0,
                             load_avg: str = "", mem_available_mb: int | None = None) -> int:
    with db_registry.cursor("runtime") as c:
        if mem_available_mb is None:
            c.execute("UPDATE runtime_credentials SET last_seen_at=%s, last_ip=%s, cpu_percent=%s, "
                      "memory_percent=%s, disk_percent=%s, tmp_percent=%s, bandwidth_percent=%s, "
                      "bandwidth_mbps=%s, load_avg=%s WHERE device_name=%s AND scope='global'",
                      (last_seen_at, last_ip, cpu_percent, memory_percent, disk_percent, tmp_percent,
                       bandwidth_percent, bandwidth_mbps, load_avg, hostname))
        else:
            c.execute("UPDATE runtime_credentials SET last_seen_at=%s, last_ip=%s, cpu_percent=%s, "
                      "memory_percent=%s, disk_percent=%s, tmp_percent=%s, bandwidth_percent=%s, "
                      "bandwidth_mbps=%s, load_avg=%s, mem_available_mb=%s, mem_reported_at=%s "
                      "WHERE device_name=%s AND scope='global'",
                      (last_seen_at, last_ip, cpu_percent, memory_percent, disk_percent, tmp_percent,
                       bandwidth_percent, bandwidth_mbps, load_avg, mem_available_mb,
                       last_seen_at, hostname))
        n = int(c.rowcount or 0)
        restore_device_state_by_device_cursor(c, hostname, last_seen_at, "%s")
        return n




def device_credential_id_any(hostname: str) -> int | None:
    row = read_one_any("runtime_credential_device_id", (hostname,))
    return int(row[0]) if row else None


def register_device_credential_any(hostname: str, token_hash: str, last_ip: str) -> dict[str, Any]:
    with _any_tx() as c:
        c.execute(_any_sql("runtime_credential_device_any_row"), (hostname,))
        row = c.fetchone()
        if row:
            status = row[1] or ""
            if status == "active":
                return {"action": "exists", "id": int(row[0])}
            return {"action": "inactive", "id": int(row[0]), "status": status}
        try:
            c.execute(_any_sql("runtime_credential_register_device"),
                      (token_hash, hostname, hostname, last_ip))
        except Exception as exc:
            from src.kernel.db_errors import duplicate_key
            if duplicate_key(exc):
                log.debug(f"register_device_credential_any duplicate: {hostname}")
                return {"action": "duplicate", "id": 0}
            raise
        return {"action": "inserted", "id": int(getattr(c, "lastrowid", 0) or 0)}


def touch_device_credential_any(hostname: str, last_seen_at: str, last_ip: str = "",
                                cpu_percent: float = 0, memory_percent: float = 0,
                                disk_percent: float = 0, tmp_percent: float = 0,
                                bandwidth_percent: float = 0, bandwidth_mbps: float = 0,
                                load_avg: str = "") -> int:
    with _any_cursor(write=True) as c:
        c.execute(_any_sql("runtime_credential_touch_device"),
                  (last_seen_at, last_ip, cpu_percent, memory_percent, disk_percent,
                   tmp_percent, bandwidth_percent, bandwidth_mbps, load_avg, hostname))
        n = int(getattr(c, "rowcount", 0) or 0)
        restore_device_state_by_device_cursor(c, hostname, last_seen_at)
        return n


def merge_duplicate_worker_credentials(dry_run: bool = True) -> dict:
    from src.domains.runtime.credential_merge import (
        merge_duplicate_worker_credentials as _impl,
    )
    return _impl(dry_run=dry_run)


def _sync_local_derived_tags(c, rid: int, name: str, scope: str,
                             engine_uid: str = "") -> None:
    try:
        import json as _json

        from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
        c.execute("SELECT scene_tags, runtime_info FROM agent_runtimes WHERE id=?", (rid,))
        row = c.fetchone()
        scene_tags = row[0] if row else ""
        engine_type = ""
        try:
            engine_type = (_json.loads((row[1] if row and len(row) > 1 else "") or "{}")
                           .get("engine_type") or "")
        except Exception:
            engine_type = ""
        sync_derived_agent_tags(c, rid, name, scope, scene_tags,
                                engine_uid=engine_uid or "", engine_type=engine_type)
    except Exception as e:
        log.warning(f"upsert_local_runtimes: agent_tags derive failed for runtime {rid}: {e}")


def _local_probe_trip_threshold() -> int:
    import os as _os
    try:
        _n = int(float(_os.environ.get("RUNTIME_PROBE_FAIL_TRIP", "2") or "2"))
    except Exception:
        return 2
    return _n if _n >= 1 else 2


def _read_local_probe_state(c, rid: int):
    try:
        _cur = c.execute(
            "SELECT COALESCE(probe_fail_count,0), COALESCE(healthy,0), "
            "COALESCE(probe_last_ok_at,'') FROM agent_runtimes WHERE id=?",
            (rid,))
        row = _cur.fetchone() if _cur is not None else c.fetchone()
    except Exception:
        return None
    if not row:
        return None
    return int(row[0] or 0), int(row[1] or 0), (row[2] or "")


def _local_probe_verdict(prev: tuple, agent: dict, trip: int) -> dict:
    prev_fail, prev_healthy, prev_last_ok = prev
    ok = bool(agent.get("healthy"))
    hard = bool(agent.get("hard"))
    fail_class = str(agent.get("probe_fail_class") or "").strip().lower()
    if not ok and not fail_class:
        hard = True
    if ok:
        return {"healthy": 1, "probe_status": "ok", "probe_fail_count": 0,
                "probe_last_ok_at": None}
    fail_count = prev_fail + 1
    if hard or fail_count >= trip or prev_healthy == 0:
        return {"healthy": 0, "probe_status": "failed", "probe_fail_count": fail_count,
                "probe_last_ok_at": prev_last_ok}
    return {"healthy": prev_healthy, "probe_status": "degraded", "probe_fail_count": fail_count,
            "probe_last_ok_at": prev_last_ok}


def upsert_local_runtimes(agents: list[dict], scope: str, owner_id: str, host_name: str,
                          now_iso: str) -> dict[str, Any]:
    import json as _json

    from src.domains.runtime.engine.health import derive_local_runtime_health

    out: dict[str, Any] = {"upserted": 0, "inserted": 0, "pruned": 0, "deduped": 0, "ids": {}}
    from src.domains.runtime.engine.engine_select import local_engine_recognition_enabled
    if not local_engine_recognition_enabled():
        out["skipped"] = True
        out["reason"] = "disable_recognize_local_engine"
        log.info("upsert_local_runtimes skipped: disable_recognize_local_engine is on "
                 "(local direct engines are not recognized)")
        return out
    names: list[str] = []
    with _any_tx() as c:
        try:
            c.execute("SET SESSION innodb_lock_wait_timeout=5")
        except Exception as _e:
            log.debug(f"src/domains/runtime/public/__init__.py best-effort skipped: {_e}")
        from src.kernel.engine_uid import derive_engine_uid
        from src.domains.runtime.engine.instances import engine_uid_seed_name
        _uid_ready = False
        try:
            c.execute("SELECT engine_uid FROM agent_runtimes LIMIT 1")
            _uid_ready = True
        except Exception:
            _uid_ready = False
        # Issue #6651: excluded engines never appear in the probe snapshot, so
        # pruning on absence would physically delete their rows (and rebind
        # references via reconcile). Keep them and mark offline/installed=0.
        try:
            from src.domains.runtime.engine.engine_exclude import (excluded_engines,
                                                                 is_engine_excluded)
            _excluded_names = []
            if excluded_engines():
                _existing_names = [r[0] for r in c.execute(
                    "SELECT DISTINCT name FROM agent_runtimes WHERE scope=? AND owner_id=? "
                    "AND credential_id=0 AND host_name=?",
                    (scope, owner_id, host_name)).fetchall()]
                for _ename in _existing_names:
                    _low = (_ename or "").strip().lower()
                    if _low and is_engine_excluded(_low, entry="local_upsert"):
                        _excluded_names.append(_low)
            if _excluded_names:
                _ph_ex = ",".join(["?"] * len(_excluded_names))
                c.execute(
                    f"UPDATE agent_runtimes SET status='offline', installed=0, healthy=0, "
                    f"probe_status='failed', probe_error=?, updated_at=? "
                    f"WHERE scope=? AND owner_id=? AND credential_id=0 AND host_name=? "
                    f"AND lower(name) IN ({_ph_ex})",
                    ("engine excluded by RUNTIME_EXCLUDE_ENGINES", now_iso,
                     scope, owner_id, host_name, *_excluded_names))
                names.extend(_excluded_names)
        except Exception as _ee:
            log.warning(f"upsert_local_runtimes excluded-engine keep skipped: {_ee}")
        for a in agents or []:
            name = (a.get("name") or "").strip().lower()
            if not name:
                continue
            names.append(name)
            _engine_uid = derive_engine_uid("", engine_uid_seed_name(name), scope, owner_id, host_name)
            _ls = _json.dumps(a.get("local_skills") or [], ensure_ascii=False)
            _detail = a.get("local_skills_detail")
            _detail_json = _json.dumps(_detail, ensure_ascii=False) if _detail is not None else ""
            row = None
            if _uid_ready:
                c.execute("SELECT id FROM agent_runtimes WHERE engine_uid=? LIMIT 1",
                          (_engine_uid,))
                row = c.fetchone()
            if not row:
                c.execute(
                    "SELECT id FROM agent_runtimes WHERE name=? AND scope=? AND owner_id=? "
                    "AND credential_id=0 AND (host_name=? OR host_name='' OR host_name IS NULL) "
                    "ORDER BY CASE WHEN host_name=? THEN 0 ELSE 1 END, id LIMIT 1",
                    (name, scope, owner_id, host_name, host_name))
                row = c.fetchone()
            if row:
                rid = int(row[0])
                _prev_state = _read_local_probe_state(c, rid)
                _verdict = (_local_probe_verdict(_prev_state, a, _local_probe_trip_threshold())
                            if _prev_state is not None else None)
                _healthy_store = (_verdict["healthy"] if _verdict else (1 if a.get("healthy") else 0))
                _status_store = (_verdict["probe_status"] if _verdict
                                 else (a.get("probe_status") or ("ok" if a.get("healthy") else "failed")))
                _error_store = a.get("probe_error", "")
                if not _error_store and a.get("probe_fail_class"):
                    _error_store = f"probe_fail_class={a.get('probe_fail_class')}"
                _derived = derive_local_runtime_health(bool(a.get("installed")), bool(_healthy_store))
                try:
                    c.execute("UPDATE agent_runtimes SET status='online', last_seen_at=?, health=? "
                              "WHERE id=?", (now_iso, _derived, rid))
                except Exception:
                    c.execute("UPDATE agent_runtimes SET status='online', last_seen_at=? WHERE id=?",
                              (now_iso, rid))
                c.execute(
                    "UPDATE agent_runtimes SET display_name=?, installed=?, cli_path=?, version=?, "
                    "healthy=?, pip_package=?, updated_at=?, local_skills=?, "
                    "skill_scan_result=?, host_name=?, "
                    "probe_status=?, probe_latency=?, probe_error=?, probe_last=?, "
                    "probe_ok_streak=CASE WHEN ? THEN COALESCE(probe_ok_streak,0)+1 ELSE 0 END "
                    "WHERE id=?",
                    (a.get("display_name", name), 1 if a.get("installed") else 0,
                     a.get("cli_path", ""), a.get("version", ""),
                     _healthy_store, a.get("pip_package", ""), now_iso,
                     _ls, _detail_json, host_name,
                     _status_store,
                     int(a.get("probe_latency") or 0),
                     _error_store, now_iso,
                     1 if a.get("healthy") else 0,
                     rid))
                if _verdict is not None:
                    try:
                        c.execute(
                            "UPDATE agent_runtimes SET probe_fail_count=?, probe_last_ok_at=? "
                            "WHERE id=?",
                            (_verdict["probe_fail_count"],
                             now_iso if _verdict["probe_last_ok_at"] is None
                             else _verdict["probe_last_ok_at"],
                             rid))
                    except Exception as _eplo:
                        log.debug(f"upsert_local_runtimes probe threshold columns skipped: {_eplo}")
                if _uid_ready:
                    _prev = c.execute("SELECT engine_uid FROM agent_runtimes WHERE id=?",
                                      (rid,)).fetchone()
                    _prev_uid = (_prev[0] or "") if _prev else ""
                    if _prev_uid and _prev_uid != _engine_uid:
                        rebase_engine_uid_references(c, _prev_uid, _engine_uid)
                    c.execute("UPDATE agent_runtimes SET engine_uid=? WHERE id=?",
                              (_engine_uid, rid))
                try:
                    from src.domains.runtime.engine.role_caps import ensure_role_caps as _ensure_rc_u
                    _ensure_rc_u(c, rid, now_iso=now_iso)
                except Exception as _ercu:
                    log.warning(f"upsert_local_runtimes role caps ensure (update) failed (runtime={rid}): {_ercu}")
                _sync_local_derived_tags(c, rid, name, scope, _engine_uid)
                out["upserted"] += 1
                out["ids"][name] = rid
                continue
            if not a.get("installed"):
                continue
            _ins_verdict = _local_probe_verdict((0, 1, ""), a, _local_probe_trip_threshold())
            if _uid_ready:
                c.execute(
                    "INSERT INTO agent_runtimes (name, display_name, installed, cli_path, version, healthy, "
                    "pip_package, scope, owner_id, local_skills, skill_scan_result, host_name, "
                    "last_seen_at, updated_at, probe_status, probe_latency, probe_last, probe_ok_streak, engine_uid) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (name, a.get("display_name", name), 1, a.get("cli_path", ""), a.get("version", ""),
                     _ins_verdict["healthy"], a.get("pip_package", ""), scope, owner_id,
                     _ls, _detail_json, host_name, now_iso, now_iso,
                     _ins_verdict["probe_status"],
                     int(a.get("probe_latency") or 0), now_iso,
                     1 if a.get("healthy") else 0, _engine_uid))
            else:
                c.execute(
                "INSERT INTO agent_runtimes (name, display_name, installed, cli_path, version, healthy, "
                "pip_package, scope, owner_id, local_skills, skill_scan_result, host_name, "
                "last_seen_at, updated_at, probe_status, probe_latency, probe_last, probe_ok_streak) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, a.get("display_name", name), 1, a.get("cli_path", ""), a.get("version", ""),
                 _ins_verdict["healthy"], a.get("pip_package", ""), scope, owner_id,
                 _ls, _detail_json, host_name, now_iso, now_iso,
                 _ins_verdict["probe_status"],
                 int(a.get("probe_latency") or 0), now_iso,
                 1 if a.get("healthy") else 0))
            rid = int(c.lastrowid or 0)
            try:
                c.execute(
                    "UPDATE agent_runtimes SET probe_fail_count=?, probe_last_ok_at=? WHERE id=?",
                    (_ins_verdict["probe_fail_count"],
                     now_iso if _ins_verdict["probe_last_ok_at"] is None
                     else _ins_verdict["probe_last_ok_at"], rid))
            except Exception as _eins:
                log.debug(f"upsert_local_runtimes insert probe threshold columns skipped: {_eins}")
            _seed_roles_l: list = []
            try:
                _dr = a.get("role_tags")
                if isinstance(_dr, list):
                    _seed_roles_l = [str(t).strip().lower() for t in _dr if str(t).strip()]
            except Exception:
                _seed_roles_l = []
            try:
                from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES as _KAR_L
                _seed_roles_l = [t for t in dict.fromkeys(_seed_roles_l) if t in _KAR_L]
            except Exception:
                _seed_roles_l = []
            try:
                from src.domains.runtime.engine.role_caps import ensure_role_caps as _ensure_rc
                _ensure_rc(c, rid, declared=_seed_roles_l, user_set=0, now_iso=now_iso)
            except Exception as _erc:
                log.warning(f"upsert_local_runtimes role caps ensure failed (runtime={rid}): {_erc}")
            c.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 ORDER BY tag",
                      (rid,))
            tags = [r[0] for r in c.fetchall()]
            c.execute("UPDATE agent_runtimes SET agent_tags=? WHERE id=?",
                      (_json.dumps(tags, ensure_ascii=False), rid))
            _sync_local_derived_tags(c, rid, name, scope, _engine_uid)
            out["inserted"] += 1
            out["ids"][name] = rid

        if names:
            ph = ",".join(["?"] * len(names))
            try:
                _stale_ids = [r[0] for r in c.execute(
                    f"SELECT id FROM agent_runtimes WHERE scope=? AND owner_id=? AND credential_id=0 "
                    f"AND host_name=? AND lower(name) NOT IN ({ph})",
                    (scope, owner_id, host_name, *names)).fetchall()]
                if _stale_ids:
                    reconcile_for_caller(c, _stale_ids, 0, reason="refresh stale engines",
                                         commit=False)
            except Exception as _se:
                log.warning(f"upsert_local_runtimes stale-cleanup rebind skipped: {_se}")
            c.execute(f"DELETE FROM agent_runtimes WHERE scope=? AND owner_id=? AND credential_id=0 "
                      f"AND host_name=? AND lower(name) NOT IN ({ph})",
                      (scope, owner_id, host_name, *names))
            out["pruned"] = int(c.rowcount or 0)
        try:
            _dup_rows = c.execute(
                "SELECT id, lower(name), scope, owner_id, COALESCE(org_id, 0), COALESCE(host_name, '') "
                "FROM agent_runtimes WHERE credential_id=0 AND id NOT IN "
                "(SELECT MIN(id) FROM agent_runtimes WHERE credential_id=0 "
                "GROUP BY lower(name), scope, owner_id, COALESCE(org_id, 0), COALESCE(host_name, ''))"
            ).fetchall()
            for _dup_id, _n, _sc, _ow, _org, _host in _dup_rows:
                _keep = c.execute(
                    "SELECT MIN(id) FROM agent_runtimes WHERE credential_id=0 AND lower(name)=? "
                    "AND scope=? AND owner_id=? AND COALESCE(org_id, 0)=? AND COALESCE(host_name, '')=?",
                    (_n, _sc, _ow, _org, _host)).fetchone()
                if _keep and _keep[0] and _keep[0] != _dup_id:
                    reconcile_for_caller(c, [_dup_id], _keep[0], commit=False)
        except Exception as _re:
            log.warning(f"upsert_local_runtimes rebind-before-dedup skipped: {_re}")
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=0 AND id NOT IN "
                  "(SELECT MIN(id) FROM agent_runtimes WHERE credential_id=0 "
                  "GROUP BY lower(name), scope, owner_id, COALESCE(org_id,0), COALESCE(host_name,''))")
        out["deduped"] = int(c.rowcount or 0)
    return out


def ensure_default_runtime(name: str, display_name: str, installed: int, cli_path: str,
                           version: str, healthy: int, pip_package: str,
                           scope: str) -> dict[str, Any]:
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if disable_recognize_local_engine():
        return {"id": 0, "created": False, "disabled": True}
    with _any_tx() as c:
        c.execute("SELECT ar.id FROM agent_runtimes ar "
                  "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                  "WHERE lower(ar.name)=? AND ar.scope=? AND ar.owner_id='' "
                  "AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') "
                  "ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC "
                  "LIMIT 1", (name, scope))
        row = c.fetchone()
        if row:
            return {"id": int(row[0]), "created": False}
        c.execute("INSERT INTO agent_runtimes (name, display_name, installed, cli_path, version, healthy, "
                  "pip_package, scope, owner_id) VALUES (?,?,?,?,?,?,?,?,'')",
                  (name, display_name, int(installed), cli_path, version, int(healthy), pip_package, scope))
        return {"id": int(c.lastrowid or 0), "created": True}


def set_agent_tags(runtime_id: int, tags: list[str]) -> int:
    import json as _json
    with _any_cursor(write=True) as c:
        c.execute("UPDATE agent_runtimes SET agent_tags=? WHERE id=?",
                  (_json.dumps(list(tags or []), ensure_ascii=False), int(runtime_id)))
        return int(c.rowcount or 0)


def set_desired_plugins(runtime_id: int, names: list[str]) -> int:
    import json as _json
    from datetime import datetime, timezone
    with _any_cursor(write=True) as c:
        c.execute("UPDATE agent_runtimes SET desired_plugins=?, updated_at=? WHERE id=?",
                  (_json.dumps(list(names or []), ensure_ascii=False),
                   datetime.now(timezone.utc).isoformat(), int(runtime_id)))
        return int(c.rowcount or 0)


def _desired_plugin_list(raw) -> list[str]:
    """期望插件列 → 保序去重名称列表（解码单点在 resolver.parse_plugin_names）。"""
    from src.domains.mgmt.plugins.resolver import parse_plugin_names
    return parse_plugin_names(raw)


def merge_desired_plugins(runtime_id: int, names: list[str]) -> dict:
    """CAS 合并期望插件列，保留控制台并发写入的既有声明（Issue #6913）。

    读 current → 追加缺失 → ``UPDATE ... WHERE id=? AND COALESCE(desired_plugins,'')=?``；
    控制台 PUT 在读取之后改写该列时 rowcount=0，重读重试，杜绝整列覆盖造成的丢失更新。
    返回 ``{"found", "added", "desired_plugins"}``；行不存在 ``found=False``。
    """
    import json as _json
    from datetime import datetime, timezone
    rid = int(runtime_id or 0)
    if rid <= 0:
        return {"found": False, "added": [], "desired_plugins": []}
    wanted = [str(n).strip() for n in (names or []) if str(n or "").strip()]
    current: list[str] = []
    # 每次 CAS 失败后重新开一条语句读取最新已提交值：MySQL 的 REPEATABLE READ 下
    # 同一事务内重读只会看到旧快照，必须离开原事务才能真正读到控制台并发写入。
    for _ in range(5):
        row = read_one_any("agent_runtimes_plugin_state", (rid,))
        if not row:
            return {"found": False, "added": [], "desired_plugins": []}
        raw = row[0] or ""
        current = _desired_plugin_list(raw)
        present = set(current)
        added = [n for n in wanted if n not in present]
        if not added:
            return {"found": True, "added": [], "desired_plugins": current}
        merged = current + added
        with _any_cursor(write=True) as c:
            c.execute(
                "UPDATE agent_runtimes SET desired_plugins=?, updated_at=? "
                "WHERE id=? AND COALESCE(desired_plugins,'')=?",
                (_json.dumps(merged, ensure_ascii=False),
                 datetime.now(timezone.utc).isoformat(), rid, raw))
            updated = int(getattr(c, "rowcount", 0) or 0)
        if updated == 1:
            return {"found": True, "added": added, "desired_plugins": merged}
    return {"found": True, "added": [], "desired_plugins": current,
            "error": "cas_conflict"}
def purge_runtime_credential(cid: str, detach_sessions: bool = True,
                            drop_capabilities: bool = True) -> dict[str, Any]:
    cid_s = str(cid)
    out: dict[str, Any] = {"rids": [], "sessions": 0, "chat_sessions": 0,
                           "caps": 0, "engines": 0, "deleted": 0}
    with _any_tx() as c:
        c.execute("SELECT id FROM agent_runtimes WHERE credential_id=?", (cid_s,))
        rids = [int(r[0]) for r in c.fetchall()]
        out["rids"] = rids
        if rids:
            ph = ",".join(["?"] * len(rids))
            if detach_sessions and drop_capabilities:
                try:
                    _rep = reconcile_for_caller(c, rids, 0, reason="revoke", commit=False)
                except Exception as _re:
                    log.warning(f"purge_runtime_credential reconcile skipped: {_re}")
                    _rep = {}
                out["sessions"] = int((_rep or {}).get("sessions_reset", 0) or 0)
                out["chat_sessions"] = int((_rep or {}).get("chat_sessions_reset", 0) or 0)
                out["caps"] = int((_rep or {}).get("capability_rows_deleted", 0) or 0)
                if not _rep:
                    c.execute(f"UPDATE devops_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["sessions"] = int(c.rowcount or 0)
                    c.execute(f"UPDATE chat_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["chat_sessions"] = int(c.rowcount or 0)
                    c.execute(f"DELETE FROM engine_capabilities WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["caps"] = int(c.rowcount or 0)
            else:
                if detach_sessions:
                    c.execute(f"UPDATE devops_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["sessions"] = int(c.rowcount or 0)
                    c.execute(f"UPDATE chat_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["chat_sessions"] = int(c.rowcount or 0)
                if drop_capabilities:
                    c.execute(f"DELETE FROM engine_capabilities WHERE runtime_id IN ({ph})", tuple(rids))
                    out["caps"] = int(c.rowcount or 0)
            c.execute(f"DELETE FROM agent_runtimes WHERE id IN ({ph})", tuple(rids))
            out["engines"] = int(c.rowcount or 0)
        c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id=?", (cid_s,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid_s,))
        out["deleted"] = int(c.rowcount or 0)
    return out


def change_credential_scope(cid: str, scope: str, repo_key: str, owner_id: str,
                           org_id: str) -> dict[str, Any]:
    import json as _json

    cid_s = str(cid)
    out: dict[str, Any] = {"credential": 0, "engines": 0, "merged": {}}
    with _any_tx() as c:
        c.execute("UPDATE runtime_credentials SET scope=?, repo_key=?, owner_id=?, org_id=? "
                  "WHERE id=?", (scope, repo_key or None, owner_id, org_id, cid_s))
        out["credential"] = int(c.rowcount or 0)

        rid_map: dict[int, int] = {}
        c.execute("SELECT id, lower(name), tags_user_set FROM agent_runtimes WHERE credential_id=?",
                  (cid_s,))
        groups: dict[str, list[tuple[int, int]]] = {}
        for rid, lname, tus in c.fetchall():
            groups.setdefault(str(lname or ""), []).append((int(rid), int(tus or 0)))
        replaced_ids: list[int] = []
        for _lname, items in groups.items():
            if len(items) < 2:
                continue
            items_sorted = sorted(items, key=lambda x: x[0])
            surviving = items_sorted[-1][0]
            replaced = [rid for rid, _ in items_sorted[:-1]]
            c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1", (surviving,))
            if not c.fetchone():
                for rid in replaced:
                    c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1", (rid,))
                    if c.fetchone():
                        c.execute("UPDATE engine_capabilities SET runtime_id=?, "
                                  "updated_at=CURRENT_TIMESTAMP WHERE runtime_id=?", (surviving, rid))
                        break
            if items_sorted[-1][1] == 0 and any(tus for _, tus in items_sorted[:-1]):
                c.execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (surviving,))
            for rid in replaced:
                rid_map[rid] = surviving
            replaced_ids.extend(replaced)
        if replaced_ids:
            _by_keep: dict[int, list[int]] = {}
            for _rid, _keep in rid_map.items():
                _by_keep.setdefault(int(_keep), []).append(int(_rid))
            for _keep, _gone in _by_keep.items():
                try:
                    reconcile_for_caller(c, _gone, _keep, reason="credential-scope-merge",
                                         commit=False)
                except Exception as _re:
                    log.warning(f"change_credential_scope reconcile skipped: {_re}")
            ph = ",".join(["?"] * len(replaced_ids))
            c.execute(f"DELETE FROM engine_capabilities WHERE runtime_id IN ({ph})", tuple(replaced_ids))
            c.execute(f"DELETE FROM agent_runtimes WHERE id IN ({ph})", tuple(replaced_ids))
        out["merged"] = {str(k): v for k, v in rid_map.items()}

        c.execute("UPDATE agent_runtimes SET scope=?, owner_id=?, org_id=?, repo_key=? "
                  "WHERE credential_id=?", (scope, owner_id, org_id, repo_key or None, cid_s))
        out["engines"] = int(c.rowcount or 0)
    if rid_map:
        from src.domains.runtime.engine.engine_select import log_engine_rows_merged
        log_engine_rows_merged(rid_map, cid_s, reason="credential-scope-merge")
    return out


_REASSIGN_TABLES = ("agent_runtimes", "runtime_credentials", "chat_conversations",
                    "devops_agent_session", "issue", "agent_tasks")


def reassign_repo_org_id(repo_key: str, org_id: str) -> dict[str, int]:
    out: dict[str, int] = {}
    with db_registry.transaction("runtime") as c:
        for tbl in _REASSIGN_TABLES:
            try:
                c.execute(f"UPDATE {tbl} SET org_id=%s WHERE repo_key=%s", (org_id, repo_key))
                out[tbl] = int(c.rowcount or 0)
            except Exception as exc:
                out[tbl] = 0
                log_msg = f"reassign_repo_org_id({tbl}) skipped: {exc}"
                try:
                    import logging
                    logging.getLogger(__name__).warning(log_msg)
                except Exception as _e:
                    log.debug(f"src/domains/runtime/public/__init__.py best-effort skipped: {_e}")
    return out


_ISSUE_ID_BY_REPO_NUMBER_SQL_S = (
    "SELECT id FROM issue WHERE repo_key=%s AND issue_number=%s ORDER BY id LIMIT 1")
_ISSUE_ID_BY_REPO_NUMBER_SQL_Q = _ISSUE_ID_BY_REPO_NUMBER_SQL_S.replace("%s", "?")

_READ_QUERIES: dict[str, str] = {
    "runtime_name_cred": "SELECT name, credential_id FROM agent_runtimes WHERE id=%s",
    "runtime_host_name": "SELECT host_name FROM agent_runtimes WHERE id=%s",
    "runtime_exists": "SELECT 1 FROM agent_runtimes WHERE id=%s LIMIT 1",
    "runtimes_by_credential": (
        "SELECT id, name, version, healthy, installed, status, last_seen_at, local_skills, "
        "skill_scan_result, worker_version, scene_tags, alias, detached_from_scenes_at, "
        "runtime_info FROM agent_runtimes WHERE credential_id=%s"),
    "runtime_ids_by_credential": "SELECT id FROM agent_runtimes WHERE credential_id=%s",
    "runtime_ages": "SELECT id, last_seen_at, updated_at FROM agent_runtimes",
    "capability_tag_hit": (
        "SELECT 1 FROM engine_capabilities WHERE runtime_id=%s AND enabled=1 "
        "AND (tag=%s OR tag='all') LIMIT 1"),
    "engine_tags_enabled": "SELECT tag FROM engine_capabilities WHERE runtime_id=%s AND enabled=1 ORDER BY tag",
    "events_a24eb5": "SELECT seq, repo_key, issue_id, agent_type, status, runtime, result FROM events WHERE seq=%s",
    "skill_d40f5e": "SELECT id FROM skill WHERE skill_name=%s AND scope=%s AND is_active=1 LIMIT 1",
    "skill_1abf56": "SELECT display_name FROM skill WHERE skill_name=%s AND is_active=1 AND scope='official'",
    "skill_820107": "SELECT id, skill_name, scope FROM skill WHERE skill_name=%s AND is_active=1 ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END LIMIT 1",
    "skill_8d3c93": "SELECT skill_name, skill_path, scope FROM skill WHERE id=%s AND is_active=1",
    "skill_21ba32": "SELECT id, skill_name, agent_type, description, scope, owner_id, file_path, category_id FROM skill WHERE skill_name=%s AND scope='repo' AND owner_id=%s AND is_active=1 LIMIT 1",
    "skill_9f2ee7": "SELECT skill_name, scope, owner_id, agent_type, category_id FROM skill WHERE id=%s AND is_active=1",
    "skill_f41425": "SELECT skill_name, owner_id, skill_path, scope FROM skill WHERE id=%s AND is_active=1",
    "skill_scope_exact": "SELECT id, skill_name, display_name, description, agent_type, category_id, scope, owner_id, created_by FROM skill WHERE is_active=1 AND scope IN ('official','repo','user') AND (skill_name=%s OR display_name=%s) ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, skill_name",
    "skill_scope_all": "SELECT id, skill_name, display_name, description, agent_type, category_id, scope, owner_id, created_by FROM skill WHERE is_active=1 AND scope IN ('official','repo','user') ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, agent_type, skill_name",
    "skill_43d037": "SELECT id, skill_name, display_name, description, agent_type, skill_path, file_path, scope, owner_id, content_hash FROM skill WHERE agent_type=%s AND is_active=1 AND scope='official' ORDER BY id",
    "skill_652318": "SELECT id FROM skill WHERE skill_name=%s AND scope='user' AND owner_id=%s",
    "skill_311fe3": "SELECT id, owner_id FROM skill WHERE skill_name=%s AND scope='user' AND is_active=1 LIMIT 1",
    "skill_94e35b": "SELECT id FROM skill WHERE skill_name=%s AND scope='official' AND is_active=1 LIMIT 1",
    "skill_015f53": "SELECT id, owner_id FROM skill WHERE skill_name=%s AND scope='repo' AND owner_id=%s AND is_active=1 LIMIT 1",
    "skill_4a8bb9": "SELECT id FROM skill WHERE skill_name=%s AND scope='repo' AND owner_id=%s AND is_active=1 LIMIT 1",
    "skill_17c0d2": "SELECT id FROM skill WHERE skill_name=%s AND scope='user' AND owner_id=%s AND is_active=1 LIMIT 1",
    "skill_da7be4": "SELECT id, content_hash, file_path, is_active FROM skill WHERE id=%s",
    "skill_1b908c": "SELECT id, content_hash, file_path FROM skill WHERE skill_name=%s AND scope=%s LIMIT 1",
    "skill_4b5014": "SELECT id, skill_name, display_name, description, agent_type, skill_path, file_path, scope, owner_id, content_hash FROM skill WHERE id=%s AND is_active=1",
    "agent_runtimes_1c267b": "SELECT model_name FROM agent_runtimes WHERE id=%s",
    "agent_runtimes_7776a6": "SELECT COALESCE(NULLIF(r.name,''), NULLIF(r.provider,''), ''), COALESCE(rc.device_name, rc.name, '') FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id WHERE r.id=%s",
    "agent_runtimes_34b97d": "SELECT name, status, healthy FROM agent_runtimes WHERE status='online' AND healthy=1 ORDER BY CASE name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END LIMIT 1",
    "agent_runtimes_a4f724": "SELECT ar.name, ar.credential_id, COALESCE(rc.device_name,''), COALESCE(rc.last_ip,''), COALESCE(ar.provider,'') FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id WHERE ar.id=%s",
    "agent_runtimes_5fd717": "SELECT status, healthy FROM agent_runtimes WHERE id=%s",
    "agent_runtimes_62d4e0": "SELECT r.credential_id, rc.scope, rc.owner_id FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=%s",
    "agent_runtimes_e6e235": "SELECT MIN(updated_at) FROM agent_runtimes",
    "agent_runtimes_808985": "SELECT ar.id FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id WHERE lower(ar.name)=%s AND ar.scope=%s AND ar.owner_id='' AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1",
    "agent_runtimes_145cfe": "SELECT ar.id FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id WHERE lower(ar.name)=%s AND ar.scope=%s AND ar.owner_id=%s AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1",
    "agent_runtimes_145cfe_excl_local": "SELECT ar.id FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id WHERE lower(ar.name)=%s AND ar.scope=%s AND ar.owner_id=%s AND ar.credential_id<>0 AND (rc.status IS NULL OR rc.status='active') ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1",
    "agent_runtimes_b84e88": "SELECT id FROM agent_runtimes WHERE lower(name)=%s AND credential_id=0 AND installed=1 ORDER BY id LIMIT 1",
    "agent_runtimes_874081": "SELECT id FROM agent_runtimes WHERE name=%s AND scope=%s AND owner_id=%s AND credential_id=0 AND (host_name=%s OR host_name='' OR host_name IS NULL) ORDER BY CASE WHEN host_name=%s THEN 0 ELSE 1 END, id LIMIT 1",
    "runtime_credentials_619821": "SELECT rc.id, rc.device_name, rc.cpu_percent, rc.memory_percent, rc.disk_percent, rc.bandwidth_percent, COALESCE(hs.health_score, 0), rc.status, rc.last_seen_at FROM runtime_credentials rc LEFT JOIN runtime_health_scores hs ON hs.runtime_id = rc.id WHERE rc.status != 'revoked'",
    "runtime_credentials_f8ea2f": "SELECT name FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_911d7f": "SELECT name, device_name FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_aff203": "SELECT scope, owner_name FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_7431a6": "SELECT id FROM runtime_credentials WHERE name=%s",
    "runtime_credentials_3cd287": "SELECT owner_name FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_ff9c0b": "SELECT owner_name, status FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_5b448f": "SELECT id, name, device_name, scope, owner_id, owner_name, status, last_seen_at, last_ip, repo_key, org_id, spec, cred_type, platform, max_concurrent FROM runtime_credentials",
    "devops_agent_session_dcd716": "SELECT id FROM devops_agent_session WHERE repo_key=%s AND agent_type='vod'",
    "devops_agent_session_a36e5f": "SELECT runtime_id FROM devops_agent_session WHERE repo_key=%s AND agent_type=%s",
    "agent_tasks_29ab8e": "SELECT repo_key, agent_type, runtime_id, user_id, issue_id FROM agent_tasks WHERE id=%s",
    "distributed_locks_4e8732": "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=%s",
    "agent_tasks_3b1cff": "SELECT trace_id, pipeline_trace_id FROM agent_tasks WHERE id=%s",
    "agent_tasks_3e8d71": "SELECT id, repo_key, issue_id FROM agent_tasks WHERE trace_id IS NULL OR trace_id='' LIMIT %s",
    "agent_type_7eae90": "SELECT agent_type, display_name, description, default_runtime_id, icon, order_num, enable FROM agent_type ORDER BY order_num, agent_type",
    "agent_type_b07f0c": "SELECT agent_type, display_name, description, default_runtime_id, icon, order_num, enable FROM agent_type WHERE agent_type=%s",
    "autopilot_executions_018f03": "SELECT findings_json, result FROM autopilot_executions WHERE id=%s",
    "agent_tasks_b6b789": "SELECT event_seq, agent_type, skill, runtime_id, repo_key FROM agent_tasks WHERE id=%s LIMIT 1",
    "agent_tasks_6e9804": "SELECT issue_id, repo_key FROM agent_tasks WHERE id=%s LIMIT 1",
    "engine_capabilities_440c87": "SELECT id, tag, priority, enabled, created_at, updated_at FROM engine_capabilities WHERE runtime_id=%s ORDER BY tag",
    "issue_id_by_repo_number": _ISSUE_ID_BY_REPO_NUMBER_SQL_S,
    "repo_im_flags_latest": (
        "SELECT auto_impl_enabled, notify_enabled FROM repo_im_group_binding "
        "ORDER BY id DESC LIMIT 1"),
}


def read_one(query: str, params: tuple = ()) -> Any | None:
    sql = _READ_QUERIES.get(query)
    if sql is None:
        raise KeyError(f"unknown read query: {query}")
    with db_registry.cursor("runtime") as c:
        c.execute(sql, params)
        return c.fetchone()


def read_all(query: str, params: tuple = ()) -> list[Any]:
    sql = _READ_QUERIES.get(query)
    if sql is None:
        raise KeyError(f"unknown read query: {query}")
    with db_registry.cursor("runtime") as c:
        c.execute(sql, params)
        return list(c.fetchall() or [])



_SKILL_LIST_COLS = ("id", "skill_name", "display_name", "description", "agent_type",
                    "scope", "owner_id", "category_id", "is_active", "is_featured",
                    "like_count", "updated_at", "org_id", "summary")


def list_skills(repo_key: str = "", q: str = "", limit: int = 50, offset: int = 0,
                active_only: bool = True) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    sql = f"SELECT {', '.join(_SKILL_LIST_COLS)} FROM skill WHERE 1=1"
    args: list[Any] = []
    if active_only:
        sql += " AND is_active=1"
    if q:
        like = f"%{q}%"
        sql += " AND (skill_name LIKE %s OR display_name LIKE %s OR description LIKE %s)"
        args += [like, like, like]
    if repo_key:
        sql += " AND (scope='official' OR owner_id=%s OR scope=%s)"
        args += [repo_key, repo_key]
    sql += " ORDER BY is_featured DESC, id DESC LIMIT %s OFFSET %s"
    args += [limit, offset]
    with db_registry.cursor("runtime") as c:
        c.execute(sql, tuple(args))
        return _rows(c)


def get_skill_detail(skill_id: int, url_expires: int = 300) -> dict[str, Any] | None:
    row = get_skill_by_id(int(skill_id))
    if not row:
        return None
    out = {k: row.get(k) for k in _SKILL_LIST_COLS if k in row}
    out["id"] = row.get("id")
    out["summary"] = row.get("description") or ""
    out["content_url"] = ""
    key = row.get("file_path") or ""
    if key:
        try:
            from src.domains.runtime.storage import get_storage

            storage = get_storage()
            if storage is not None:
                out["content_url"] = storage.temporary_url(key, int(url_expires))
        except Exception as exc:
            log.warning(f"skill content_url unavailable: {exc}")
    return out


def list_all_engine_capabilities(limit: int = 500, enabled_only: bool = False) -> list[dict[str, Any]]:
    sql = ("SELECT id, runtime_id, tag, max_concurrent, priority, enabled, updated_at "
           "FROM engine_capabilities")
    if enabled_only:
        sql += " WHERE enabled=1"
    sql += " ORDER BY runtime_id, priority DESC, tag LIMIT %s"
    with db_registry.cursor("runtime") as c:
        c.execute(sql, (max(1, min(int(limit), 500)),))
        return _rows(c)


def get_runtime_credential_meta(runtime_id: int) -> dict[str, Any] | None:
    sql = ("SELECT rc.id, rc.name, rc.device_name, rc.scope, rc.owner_id, rc.owner_name, "
           "rc.repo_key, rc.status, rc.last_seen_at, rc.last_ip, rc.spec, rc.org_id, "
           "rc.cpu_percent, rc.memory_percent, rc.disk_percent, rc.load_avg "
           "FROM runtime_credentials rc WHERE rc.id=?")
    with _any_cursor() as c:
        c.execute(sql, (int(runtime_id),))
        rows = _rows(c)
    return rows[0] if rows else None


_META_NAMESPACES = ("a2a-redo", "bot_token_health", "allow_signup", "enable_aligned",
                    "admin_initialized", "global_bot_usernames", "global_bot_token_status",
                    "skill_sync", "scene_sync")


def get_meta_namespace(namespace: str, limit: int = 200) -> dict[str, str]:
    ns = (namespace or "").strip()
    if ns not in _META_NAMESPACES:
        raise ValueError(f"namespace '{ns}' 未登记（拒绝读取）")
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT `key`, `value` FROM meta WHERE `key`=%s OR `key` LIKE %s "
                  "ORDER BY `key` LIMIT %s", (ns, ns + ":%", max(1, min(int(limit), 500))))
        rows = c.fetchall()
    return {r[0]: r[1] for r in rows}


def tasks_brief_many(task_ids: list[int]) -> list[dict[str, Any]]:
    ids = [int(t) for t in (task_ids or []) if str(t).strip().isdigit() or isinstance(t, int)]
    if not ids:
        return []
    ids = ids[:200]
    marks = ",".join(["%s"] * len(ids))
    with db_registry.cursor("runtime") as c:
        c.execute(f"SELECT id, repo_key, agent_type, skill, status, exit_code, "
                  f"runtime_id, event_seq, started_at, completed_at, created_at "
                  f"FROM agent_tasks WHERE id IN ({marks})", tuple(ids))
        rows = _rows(c)
    order = {tid: i for i, tid in enumerate(ids)}
    rows.sort(key=lambda r: order.get(int(r["id"]), 10**9) if r.get("id") is not None else 10**9)
    return rows


def task_stats_extended(repo_key: str = "", since: str | None = None) -> dict[str, Any]:
    base = task_stats(repo_key, since)
    with db_registry.cursor("runtime") as c:
        sql = ("SELECT COUNT(*) AS total, "
               "SUM(CASE WHEN status IN ('completed','success') THEN 1 ELSE 0 END) AS done, "
               "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed, "
               "AVG(CASE WHEN started_at IS NOT NULL AND completed_at IS NOT NULL "
               "     THEN TIMESTAMPDIFF(SECOND, started_at, completed_at) END) AS avg_duration_s "
               "FROM agent_tasks WHERE 1=1")
        args: list[Any] = []
        if repo_key:
            sql += " AND repo_key=%s"
            args.append(repo_key)
        if since:
            sql += " AND created_at>=%s"
            args.append(since)
        c.execute(sql, tuple(args))
        row = c.fetchone()
        cols = [d[0] for d in (c.description or [])]
    return {"by_status": base, "aggregate": dict(zip(cols, row)) if row else {}}


def runtime_ids_by_engine_uids(uids: list[str]) -> list[int]:
    _uids = [u for u in (uids or []) if str(u or "").strip()]
    if not _uids:
        return []
    placeholders = ",".join("?" * len(_uids))
    with _any_cursor() as c:
        c.execute(
            f"SELECT id, engine_uid FROM agent_runtimes WHERE engine_uid IN ({placeholders})",
            tuple(_uids),
        )
        rows = c.fetchall()
    found = {row[1]: row[0] for row in rows}
    return [int(found[u]) if found.get(u) else 0 for u in _uids]


def health() -> dict[str, Any]:
    try:
        with db_registry.cursor("runtime") as c:
            c.execute("SELECT COUNT(*) FROM agent_runtimes")
            n = c.fetchone()[0]
        return {"ok": True, "runtimes": n, "dsn_configured": bool(db_registry.dsn_of("runtime"))}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:160], "dsn_configured": bool(db_registry.dsn_of("runtime"))}


def scan_webhook_inbox_events(*, after_created_at: str = "", after_id: str = "",
                              tokens=(), limit: int = 0) -> dict:
    """Scan runtime webhook inbox rows after a cursor (mgmt-side consumer read口)."""
    from src.domains.runtime.webhook_inbox import scan_inbox_events_after

    return scan_inbox_events_after(
        after_created_at=after_created_at, after_id=after_id,
        tokens=tokens, limit=limit)


__all__ = ['distributed_lock', 'reconcile_pipeline_progress', 'create_task_via_issue',
           'scan_webhook_inbox_events',
           'finalize_org_issue_aggregation', 'get_issue_task_digests',
           'get_latest_task_digest', 'update_event_status', 'trigger_org_aggregate',
           'ensure_issue_card', 'update_issue_card_fields', 'ensure_agent_session', 'update_agent_session_fields', 'delete_agent_sessions', 'update_issue_agent_session_fields', "available", "list_runtimes", "list_runtimes_rows", "get_runtime",
           "task_stats", "append_task_message", "aggregate_counts", "get_skill_by_id",
           "get_skill_content_hash", "count_skills", "latest_task_for_event",
           "task_brief", "list_credential_rows", "list_credential_reject_states",
           "record_credential_reject_state", "reset_credential_reject_state",
           "list_repo_credentials", "has_engine_capability", "list_engine_capabilities",
           "runtime_credentials_visible_rows",
           "list_engine_tags", "query_events", "count_events", "group_events", "get_autopilot_execution", "upsert_engine_capability",
           "delete_engine_capability", "update_engine_capability", "renew_channel_lease", "acquire_channel_lease", "release_channel_lease",
           "role_caps_inventory", "role_tag_domain", "engine_cap_tag_exists", "removing_leaves_no_role", "release_all_leases", "heartbeat_instance", "list_active_instances", "health",
           "runtime_ids_by_engine_uids",
           "purge_user_rows", "delete_chat_conversations", "delete_vod_conversations",
           "detach_agent_sessions", "clear_agent_session_runtime", "ensure_agent_session",
           "stamp_task_traces", "reconcile_engine_references",
           "vod_session_id_by_repo_any", "chat_conversations_delete_by_im_channel_any",
           "vod_conversation_delete_by_session_any", "vod_agent_session_ensure_any",
           "mark_detach_rebound", "delete_autopilot_executions", "set_autopilot_findings",
           "set_repo_im_notifications", "add_event_action_filter",
           "update_event_action_filter", "delete_event_action_filter",
           "update_skill_content", "update_skill_obs", "update_skill_category_tags", "insert_skill", "create_skill_row",
           "delete_skill_row", "delete_skill_by_id", "adjust_skill_like_count",
           "credential_id_by_uid_any",
           "insert_runtime_credential", "rename_runtime_credential",
           "set_runtime_credential_max_concurrent", "set_runtime_credential_scope",
           "delete_runtime_credential", "runtime_credential_revoke_snapshot",
           "upsert_repo_credential", "clear_repo_credential",
           "ensure_device_credential", "touch_credential_metrics",
           "device_credential_id_any", "register_device_credential_any",
           "merge_duplicate_worker_credentials", "engine_archive_policy",
           "touch_device_credential_any",
           "upsert_local_runtimes", "ensure_default_runtime", "set_agent_tags", "set_desired_plugins",
           "purge_runtime_credential", "change_credential_scope", "reassign_repo_org_id",
           "list_skills", "get_skill_detail", "list_all_engine_capabilities",
           "get_runtime_credential_meta", "get_meta_namespace", "tasks_brief_many",
           "task_stats_extended",
           "read_one", "read_all",
           "read_one_any", "read_all_any", "exec_any", "get_meta_value_any",
           "set_meta_value_any", "set_meta_if_absent", "set_meta_values_any",
           "merge_meta_json_any", "list_featured_skills_any",
           "query_events_any", "event_dashboard_metrics",
           "dashboard_task_status_counts", "dashboard_issue_status_counts",
           "dashboard_stuck_tasks", "dashboard_failed_tasks", "dashboard_task_by_source",
           "dashboard_today_status_counts", "dashboard_running_counts",
           "dashboard_avg_durations", "dashboard_workers", "dashboard_local_runtimes",
           "dashboard_runtimes_with_credential", "credential_brief", "credential_scope_owner",
           "runtime_credential_alert_owners",
           "task_event_map", "runtime_device_map", "agent_sessions_with_runtime",
           "efficiency_issue_contrib", "task_issue_attribution",
           "efficiency_issue_rows", "efficiency_issue_detail_rows", "efficiency_task_rows",
           "autopilot_execution_detail_any",
           "task_status_counts_by_created_any", "task_status_counts_by_completed_any",
           "task_timeout_counts_by_repo_any", "task_timing_rows_any",
           "event_cascade_counts_by_repo_any", "online_credential_count_any",
           "health_task_rows_total", "health_task_status_counts",
           "health_task_inflight_count", "health_runtime_rows",
           "task_sampler_snapshot_any",
           "issue_stage_status_rows", "issue_latest_agent_nodes_batch",
           "task_issue_id_rows", "runtime_credential_display_names", "runtime_engine_names",
           "issue_business_stage_status_any", "issue_state_stage_any", "segment_task_rows_any",
           "a2a_active_event_rows", "a2a_active_dup_rows", "a2a_window_dedup_rows",
           "a2a_storm_event_times", "a2a_storm_skip_rows",
           "runtime_credentials_gap_rows_any", "runtime_credentials_silent_rows_any",
           "mark_silent_devices", "restore_device_state_by_id_cursor",
           "restore_device_state_by_device_cursor",
           "agent_task_activity_rows_any", "runtime_credentials_gap_rows",
           "runtime_credentials_silent_rows", "agent_task_activity_rows",
           "agent_tasks_terminal_any",
           "agent_runtime_health_snapshot_any",
           "runtime_credential_sample_rows_any",
           "obs_overview_task_rows_any", "obs_overview_credential_status_rows_any",
           "skill_agent_type_by_priority_any", "skill_rebind_candidate_rows_any",
           "qa_gate_latest_event_any", "qa_gate_latest_pr_payload_any",
           "event_routing_payload",
           "takeover_session_status_any",
           "takeover_finish_requested_any",
           "takeover_touch_updated_at_any",
           "inflight_task_count_any",
           "runtime_heartbeat_alive_any",
           "cancel_issue_core", "cancel_task", "cancel_direct_task", "run_pipeline",
           "run_git", "clone_auth_scheme_for", "storage_save_bytes", "storage_delete_object","local_engine_recognition_disabled", "local_engine_exclusion_active", "readonly_sandbox_audit_events", "readonly_external_api_audit_events", "AuditQueryError",]



def xwrite_apply(action: str, payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
    from src.kernel import cross_write as xw

    handlers = {
        "engine_cap_upsert": lambda p: upsert_engine_capability(
            int(p["rid"]), str(p["tag"]), priority=int(p.get("priority", 50))),
        "engine_cap_update": lambda p: update_engine_capability(
            int(p["rid"]), str(p["tag"]), int(p.get("priority", 50)), int(p.get("enabled", 1))),
        "engine_cap_delete": lambda p: delete_engine_capability(
            int(p["rid"]), p.get("tag")),
        "engine_cap_delete_all": lambda p: delete_engine_capability(int(p["rid"])),
        "task_message_append": lambda p: append_task_message(
            str(p["task_id"]), str(p.get("actor", "system")), str(p.get("content", "")),
            msg_type=str(p.get("type", "message"))),
        "agent_session_ensure": lambda p: {"created": ensure_agent_session(
            str(p["session_id"]), str(p["repo_key"]), str(p["agent_type"]),
            str(p.get("status", "idle")))},
        "agent_session_clear": lambda p: {"cleared": clear_agent_session_runtime(
            str(p["repo_key"]), str(p["agent_type"]))},
        "repo_credential_upsert": lambda p: upsert_repo_credential(
            str(p["repo_key"]), str(p["cred_type"]), str(p["value"]),
            str(p.get("updated_at", ""))),
        "repo_credential_clear": lambda p: {"cleared": clear_repo_credential(
            str(p["repo_key"]), str(p["cred_type"]), str(p.get("updated_at", "")))},
        "engine_refs_reconcile": lambda p: reconcile_engine_references(
            list(p.get("runtime_ids") or []), int(p.get("keep_id") or 0),
            reason=str(p.get("reason") or "")),
    }
    fn = handlers.get(action)
    if fn is None:
        raise ValueError(f"unregistered xwrite action: {action!r}")
    if not xw.claim_applied(idempotency_key, action):
        return {"status": "duplicate", "action": action, "idempotency_key": idempotency_key}
    result = fn(payload or {})
    return {"status": "applied", "action": action, "result": result}



def upsert_event_active_guard(repo_key: str, issue_id: str, agent_type: str, seq: int,
                              created_at: str = "") -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT INTO event_active_guard (repo_key, issue_id, agent_type, seq, created_at) "
                  "VALUES (%s, %s, %s, %s, COALESCE(NULLIF(%s, ''), NOW())) "
                  "ON DUPLICATE KEY UPDATE seq=VALUES(seq)",
                  (repo_key, str(issue_id), agent_type, int(seq), created_at or ""))
        return int(c.rowcount or 0)


def upsert_issue_agent_session(session_id: str, repo_key: str, agent_type: str,
                               issue_id: str, runtime_session_id: str = "",
                               session_engine: str = "", status: str = "active") -> dict[str, Any]:
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE issue_agent_session SET runtime_session_id=%s, session_engine=%s, "
                  "status=%s, last_active_at=NOW() "
                  "WHERE repo_key=%s AND agent_type=%s AND issue_id=%s",
                  (runtime_session_id, session_engine, status, repo_key, agent_type,
                   str(issue_id)))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated", "id": session_id}
        try:
            c.execute("INSERT INTO issue_agent_session "
                      "(id, repo_key, agent_type, issue_id, runtime_session_id, session_engine, "
                      "status, last_active_at, created_at) "
                      "VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW())",
                      (session_id, repo_key, agent_type, str(issue_id), runtime_session_id,
                       session_engine, status))
            return {"action": "inserted", "id": session_id}
        except Exception as exc:
            log.info(f"issue agent session upsert raced ({session_id}): {exc}")
            c.execute("UPDATE issue_agent_session SET runtime_session_id=%s, session_engine=%s, "
                      "status=%s, last_active_at=NOW() "
                      "WHERE repo_key=%s AND agent_type=%s AND issue_id=%s",
                      (runtime_session_id, session_engine, status, repo_key, agent_type,
                       str(issue_id)))
            return {"action": "updated_after_conflict", "id": session_id}


def upsert_scene_category(name: str, slug: str, icon: str = "", order_num: int = 0,
                          is_active: int = 1, updated_by: str = "") -> dict[str, Any]:
    from src.kernel.id_gen import uuid7_str

    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE scene_category SET name=%s, icon=%s, order_num=%s, is_active=%s, "
                  "updated_by=%s, updated_at=NOW() WHERE slug=%s",
                  (name, icon, int(order_num), int(is_active), updated_by, slug))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated", "slug": slug}
        try:
            new_id = uuid7_str()
            c.execute("INSERT INTO scene_category "
                      "(id, name, slug, icon, order_num, is_active, created_by, updated_by, "
                      "created_at, updated_at) "
                      "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())",
                      (new_id, name, slug, icon, int(order_num), int(is_active), updated_by,
                       updated_by))
            return {"action": "inserted", "id": new_id}
        except Exception as exc:
            log.info(f"scene category upsert raced ({slug}): {exc}")
            c.execute("UPDATE scene_category SET name=%s, icon=%s, order_num=%s, is_active=%s, "
                      "updated_by=%s, updated_at=NOW() WHERE slug=%s",
                      (name, icon, int(order_num), int(is_active), updated_by, slug))
            return {"action": "updated_after_conflict", "slug": slug}


def record_event_skipped(repo_key: str, issue_id: str, event_type: str, reason: str,
                         detail: str = "") -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail, "
                  "created_at) VALUES (%s, %s, %s, %s, %s, NOW())",
                  (repo_key, str(issue_id), event_type, reason, detail))
        return int(getattr(c, "lastrowid", 0) or 0)



_CONV_COLS = ("id", "user_id", "agent_session_id", "runtime_session_id", "user_gitcode_token",
              "repo_key", "im_channel_id", "title", "status", "created_at", "updated_at",
              "conv_type", "issue_number", "deleted_at", "deleted_by")


def list_user_conversations(user_id: int, repo_key: str = "", limit: int = 20) -> list[dict]:
    sql = (f"SELECT {', '.join(_CONV_COLS)} FROM chat_conversations "
           "WHERE user_id=%s AND deleted_at IS NULL")
    args: list[Any] = [user_id]
    if repo_key:
        sql += " AND repo_key=%s"
        args.append(repo_key)
    sql += " ORDER BY updated_at DESC LIMIT %s"
    args.append(max(1, min(int(limit), 200)))
    with db_registry.cursor("runtime") as c:
        c.execute(sql, tuple(args))
        rows = _rows(c)
    return [{
        "id": r["id"], "user_id": r["user_id"], "agent_session_id": r["agent_session_id"] or "",
        "runtime_session_id": r["runtime_session_id"] or "",
        "user_gitcode_token": r["user_gitcode_token"] or "", "repo_key": r["repo_key"] or "",
        "im_channel_id": r["im_channel_id"], "title": r["title"], "status": r["status"],
        "created_at": r["created_at"], "updated_at": r["updated_at"],
        "conv_type": r["conv_type"] or "general", "issue_number": r["issue_number"] or 0,
        "deleted_at": r["deleted_at"], "deleted_by": r["deleted_by"] or "",
    } for r in rows]


def get_scene_category(category_id: int) -> dict[str, Any] | None:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, name, slug, icon, order_num, is_active FROM scene_category "
                  "WHERE id=%s", (int(category_id),))
        rows = _rows(c)
    return rows[0] if rows else None


def list_scene_categories(active_only: bool = True) -> list[dict[str, Any]]:
    sql = "SELECT id, name, slug, icon, order_num, is_active FROM scene_category"
    if active_only:
        sql += " WHERE is_active=1"
    sql += " ORDER BY order_num, id"
    with db_registry.cursor("runtime") as c:
        c.execute(sql)
        return _rows(c)


def list_featured_skills(ordered_ids: list[int] | None = None, limit: int = 5) -> list[dict[str, Any]]:
    cols = ("id", "skill_name", "display_name", "description", "agent_type",
            "is_featured", "like_count", "category_id",
            "cat_l1_id", "cat_l2_id", "tags", "summary")
    sel = f"SELECT {', '.join(cols)} FROM skill WHERE is_active=1 AND is_featured=1 AND scope='official'"
    out: list[dict[str, Any]] = []
    with db_registry.cursor("runtime") as c:
        if ordered_ids:
            ph = ",".join(["%s"] * len(ordered_ids))
            c.execute(f"{sel} AND id IN ({ph})", tuple(ordered_ids))
            rows = {r["id"]: r for r in _rows(c)}
            for item_id in ordered_ids:
                r = rows.get(int(item_id))
                if r:
                    out.append(_skill_row(r))
            if len(out) < limit:
                c.execute(f"{sel} AND id NOT IN ({ph}) ORDER BY like_count DESC", tuple(ordered_ids))
                out.extend(_skill_row(r) for r in _rows(c))
        else:
            c.execute(f"{sel} ORDER BY like_count DESC LIMIT %s", (max(1, int(limit)),))
            out = [_skill_row(r) for r in _rows(c)]
    return out[:max(1, int(limit))]


def _skill_row(r: dict[str, Any]) -> dict[str, Any]:
    return {"id": r["id"], "skill_name": r["skill_name"],
            "display_name": r["display_name"] or r["skill_name"],
            "description": r["description"] or "", "agent_type": r["agent_type"] or "",
            "is_featured": r["is_featured"], "like_count": r["like_count"],
            "category_id": r["category_id"] or 0,
            "cat_l1_id": r.get("cat_l1_id") or 0,
            "cat_l2_id": r.get("cat_l2_id") or 0,
            "tags": r.get("tags") or "",
            "summary": r.get("summary") or ""}


def list_active_credential_ids() -> list[int]:
    with _any_cursor() as c:
        c.execute("SELECT id FROM runtime_credentials WHERE status='active' ORDER BY id DESC")
        return [r["id"] for r in _rows(c)]


def _norm_repo_keys(repo_keys) -> list[str]:
    from src.kernel.repo_key import to_repo_key

    out: list[str] = []
    for item in repo_keys or []:
        for part in str(item or "").replace("\n", ",").split(","):
            raw = part.strip()
            if not raw:
                continue
            try:
                key = to_repo_key(raw)
            except Exception:
                continue
            if key and key not in out:
                out.append(key)
    return out


def credential_repo_keys(credential_id: int) -> list[str]:
    cid = int(credential_id or 0)
    if cid <= 0:
        return []
    with _any_cursor() as c:
        c.execute("SELECT repo_key FROM grape_t_runtime_credential_repos "
                  "WHERE credential_id=? ORDER BY seq, id", (cid,))
        bound = [str(r[0] or "") for r in (c.fetchall() or [])]
        c.execute("SELECT COALESCE(repo_key,''), COALESCE(owner_id,''), COALESCE(scope,'') "
                  "FROM runtime_credentials WHERE id=?", (cid,))
        row = c.fetchone()
    keys = [k for k in bound if k]
    if row and str(row[2] or "") == "repo":
        from src.kernel.repo_key import to_repo_key as _trk

        for raw in (row[0], row[1]):
            raw = str(raw or "").strip()
            if not raw:
                continue
            try:
                key = _trk(raw)
            except Exception:
                continue
            if key and key not in keys:
                keys.append(key)
    return keys


def credential_repo_set(credential_id: int) -> set[str]:
    return normalize_repo_names(credential_repo_keys(credential_id))


def normalize_repo_names(keys) -> set[str]:
    from src.kernel.repo_key import from_repo_key as _frk
    from src.kernel.repo_key import repo_key_claim_fold
    out: set[str] = set()
    for k in (keys or ()):
        name = repo_key_claim_fold((_frk(k) or "").strip())
        if name:
            out.add(name)
    return out


def credential_repo_set_with_primary(credential_id, owner_id,
                                     cache: dict | None = None,
                                     log_tag: str = "repo_set") -> set[str]:
    from src.kernel.repo_key import from_repo_key as _frk
    from src.kernel.db_errors import DB_ERRORS
    cid = int(credential_id or 0)
    if cache is not None and cid in cache:
        return cache[cid]
    own: set[str] = set()
    if cid:
        try:
            own = set(credential_repo_set(cid) or ())
        except DB_ERRORS as e:
            log.error(f"{log_tag}: repo set resolve failed cred={cid}: {e}")
    from src.kernel.repo_key import repo_key_claim_fold
    primary = repo_key_claim_fold((_frk(owner_id or "") or "").strip())
    if primary:
        own.add(primary)
    if cache is not None and cid:
        cache[cid] = own
    return own


def repo_set_excludes(own, repo_folded: str) -> bool:
    if not repo_folded:
        return False
    return repo_folded not in (own or ())


def credential_repo_map(credential_ids=None) -> dict[int, list[str]]:
    ids = [int(x) for x in (credential_ids or []) if int(x or 0) > 0]
    out: dict[int, list[str]] = {}
    if not ids:
        return out
    chunks = [ids[i:i + 200] for i in range(0, len(ids), 200)]
    with _any_cursor() as c:
        for chunk in chunks:
            ph = ",".join(["?"] * len(chunk))
            c.execute("SELECT credential_id, repo_key FROM grape_t_runtime_credential_repos "
                      f"WHERE credential_id IN ({ph}) ORDER BY seq, id", tuple(chunk))
            for cid, key in (c.fetchall() or []):
                out.setdefault(int(cid), []).append(str(key or ""))
    return out


def set_credential_repos(credential_id: int, repo_keys, scope: str = "") -> list[str]:
    cid = int(credential_id or 0)
    keys = _norm_repo_keys(repo_keys)
    if cid <= 0:
        return []
    from src.kernel.id_gen import uuid7_str
    with _any_cursor(write=True) as c:
        c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id=?", (cid,))
        if scope == "repo":
            for _seq, key in enumerate(keys):
                c.execute("INSERT OR IGNORE INTO grape_t_runtime_credential_repos "
                          "(id, credential_id, repo_key, seq) VALUES (?,?,?,?)",
                          (uuid7_str(), cid, key, _seq))
            if keys:
                primary = keys[0]
                c.execute("UPDATE runtime_credentials SET repo_key=?, owner_id=? WHERE id=? "
                          "AND (COALESCE(repo_key,'')<>? OR COALESCE(owner_id,'')<>?)",
                          (primary, primary, cid, primary, primary))
                # Issue #6713：主仓变更同步引擎注册行（agent_runtimes.repo_key/owner_id），
                # 否则删/换主仓后引擎仍指向已解绑仓库，派发与场景同步读到旧归属。
                # 按引擎行自身值判断漂移：凭据行已对齐而引擎行指旧仓的存量行同样要被拉回。
                c.execute("UPDATE agent_runtimes SET repo_key=?, owner_id=? "
                          "WHERE credential_id=? "
                          "AND (COALESCE(repo_key,'')<>? OR COALESCE(owner_id,'')<>?)",
                          (primary, primary, cid, primary, primary))
    return keys if scope == "repo" else []


def set_credential_org_id(credential_id: int, org_id: str) -> int:
    """只更新凭据行与其引擎行的兼容列 `org_id`（不改 scope / 主仓 / 绑定集合）。

    `org_id` 只是默认仓所属组织的展示沿用值，不参与授权；改绑定把它带到新组织时
    不应借 scope 切换原语——那会改写 scope/主仓并对同凭据重名引擎行做合并删除。
    返回被更新的凭据行数。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return 0
    _org = str(org_id or "")
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET org_id=? WHERE id=? "
                  "AND COALESCE(org_id,'')<>?", (_org, cid, _org))
        changed = int(c.rowcount or 0)
        c.execute("UPDATE agent_runtimes SET org_id=? WHERE credential_id=? "
                  "AND COALESCE(org_id,'')<>?", (_org, cid, _org))
    return changed


def list_runtime_credentials(org_id: str = "", personal_org: bool = True) -> list[dict[str, Any]]:
    """凭据列表（不含 token_hash/明文）。非个人组织严格按 org_id 过滤，个人组织返回全部。

    返回列与 settings `list_runtime_credentials` 一致；repo_key 由调用方按需转显示值。
    `repo_keys` 为完整绑定集合（绑定表 ∪ 主仓库，Issue #5237）。
    """
    _base_cols = ("id, name, device_name, scope, owner_id, owner_name, status, "
                  "last_seen_at, created_at, repo_key")
    _where = ""
    sql = ("SELECT id, name, device_name, scope, owner_id, owner_name, status, "
           "last_seen_at, created_at, repo_key, max_concurrent FROM runtime_credentials")
    args: list[Any] = []
    if org_id and not personal_org:
        _where = " WHERE org_id=?"
        args.append(org_id)
    with _any_cursor() as c:
        try:
            c.execute(f"SELECT {_base_cols}, max_concurrent, cred_type, platform FROM runtime_credentials"
                      + _where + " ORDER BY id DESC", tuple(args))
            rows = _rows(c)
        except Exception:
            c.execute(f"SELECT {_base_cols} FROM runtime_credentials"
                      + _where + " ORDER BY id DESC", tuple(args))
            rows = _rows(c)
            for _r in rows:
                _r["max_concurrent"] = 0
                _r["cred_type"] = ""
                _r["platform"] = ""
    bound = credential_repo_map([r["id"] for r in rows])
    out = []
    for r in rows:
        primary = r["repo_key"] or ""
        keys = list(bound.get(int(r["id"]), []))
        if str(r["scope"] or "") == "repo":
            for raw in (primary, r["owner_id"] or ""):
                key = str(raw or "").strip()
                if key and key not in keys:
                    keys.append(key)
        out.append({"id": r["id"], "name": r["name"], "device_name": r["device_name"] or "",
                    "scope": r["scope"], "owner_id": r["owner_id"], "owner": r["owner_name"] or "",
                    "status": r["status"], "last_seen_at": r["last_seen_at"],
                    "created_at": r["created_at"], "repo_key": primary, "repo_keys": keys,
                    "cred_type": (r.get("cred_type") or "worker"),
                    "platform": (r.get("platform") or ""),
                    "max_concurrent": int(r.get("max_concurrent") or 0)})
    return out


def count_online_engines_by_credential() -> dict[int, int]:
    counts: dict[int, int] = {}
    try:
        if db_registry.db_lock_held():
            _ctx = db_registry.cursor_for("runtime")
        else:
            _ctx = db_registry.read_cursor_for("runtime")
        with _ctx as c:
            c.execute(
                "SELECT credential_id, status, healthy, installed, last_seen_at "
                "FROM agent_runtimes WHERE credential_id IS NOT NULL")
            rows = c.fetchall()
        for cid, status, healthy, installed, last_seen in rows:
            _cid = int(cid or 0)
            if _cid:
                _online = (derive_runtime_health(status or "offline", last_seen) == "online"
                           and bool(healthy) and bool(installed))
            else:
                _online = derive_local_runtime_health(bool(installed), bool(healthy)) == "online"
            if _online:
                counts[_cid] = counts.get(_cid, 0) + 1
    except Exception as e:  # noqa: BLE001 - 聚合失败不阻断列表展示
        log.warning("count_online_engines_by_credential failed: %s", e)
    return counts


_AUTOPILOT_EXEC_PAGE_COLS = (
    "e.id, e.task_id, e.status, e.retry_count, e.result, e.error, e.started_at, "
    "e.completed_at, e.created_at, e.agent_type, e.findings_json")
_AUTOPILOT_EXEC_COMPAT_COLS: dict[str, tuple[str, str]] = {
    "issue_number": ("e.issue_number", "'' AS issue_number"),
    "agent_task_id": ("e.agent_task_id", "'' AS agent_task_id"),
}
_AUTOPILOT_EXEC_FILTERS: dict[str, str] = {
    "task": "e.task_id=?",
    "status": "e.status=?",
}


def list_autopilot_executions(task_id: int | None = None, status: str = "",
                              limit: int = 50, offset: int = 0,
                              task_ids: set[int] | None = None) -> dict[str, Any]:
    lim = max(1, min(int(limit), 200))
    off = max(0, int(offset))
    conds, args = [], []
    if task_id is not None:
        conds.append(_AUTOPILOT_EXEC_FILTERS["task"])
        args.append(int(task_id))
    if status:
        conds.append(_AUTOPILOT_EXEC_FILTERS["status"])
        args.append(status)
    if task_ids is not None:
        ids = sorted({int(x) for x in task_ids})
        if ids:
            conds.append("e.task_id IN (" + ",".join("?" * len(ids)) + ")")
            args.extend(ids)
        else:
            conds.append("1=0")
    where = (" AND " + " AND ".join(conds)) if conds else ""
    with _any_cursor() as c:
        c.execute("SELECT * FROM autopilot_executions LIMIT 0")
        cols = {str(d[0] or "") for d in (getattr(c, "description", None) or [])}
        compat = ", ".join(present if name in cols else missing
                           for name, (present, missing) in _AUTOPILOT_EXEC_COMPAT_COLS.items())
        c.execute(f"SELECT {_AUTOPILOT_EXEC_PAGE_COLS}, {compat} "
                  f"FROM autopilot_executions e WHERE 1=1{where} "
                  f"ORDER BY e.id DESC LIMIT ? OFFSET ?", tuple(args + [lim, off]))
        rows = c.fetchall()
        c.execute(f"SELECT COUNT(*) FROM autopilot_executions e WHERE 1=1{where}", tuple(args))
        total_row = c.fetchone()
    keys = ("id", "task_id", "status", "retry_count", "result", "error", "started_at",
            "completed_at", "created_at", "agent_type", "findings_json", "issue_number",
            "agent_task_id")
    return {"executions": [dict(zip(keys, tuple(r))) for r in rows],
            "total": int(total_row[0]) if total_row else 0,
            "limit": lim, "offset": off}


def autopilot_execution_activity(task_ids) -> dict[int, list[dict]]:
    ids = sorted({int(x) for x in (task_ids or []) if str(x).strip().isdigit()})
    if not ids:
        return {}
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(
            "SELECT task_id, agent_task_id, created_at FROM autopilot_executions "
            f"WHERE task_id IN ({ph}) AND status IN ('running', 'dispatched')",
            tuple(ids))
        rows = c.fetchall() or []
        agent_ids = [str(r[1]) for r in rows if r[1]]
        latest: dict[str, str] = {}
        if agent_ids:
            ph2 = ",".join(["?"] * len(agent_ids))
            c.execute(
                f"SELECT task_id, MAX(created_at) FROM task_messages "
                f"WHERE task_id IN ({ph2}) GROUP BY task_id",
                tuple(agent_ids))
            latest = {str(tid): str(stamp or "") for tid, stamp in (c.fetchall() or [])}
    out: dict[int, list[dict]] = {}
    for task_id, agent_task_id, created_at in rows:
        out.setdefault(int(task_id), []).append({
            "agent_task_id": str(agent_task_id or ""),
            "created_at": str(created_at or ""),
            "latest_message_at": latest.get(str(agent_task_id or ""), ""),
        })
    return out


def get_meta(key: str) -> str:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT value FROM meta WHERE `key`=%s", (key,))
        rows = _rows(c)
    return (rows[0]["value"] or "") if rows else ""


def set_meta_value(key: str, value: str) -> None:
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE meta SET value=%s WHERE `key`=%s", (value, key))
        if not getattr(c, "rowcount", 0):
            try:
                c.execute("INSERT INTO meta (`key`, value) VALUES (%s, %s)", (key, value))
            except Exception:
                c.execute("UPDATE meta SET value=%s WHERE `key`=%s", (value, key))



_CONV_COLS_SQL = ", ".join(_CONV_COLS)
CHAT_MESSAGE_COLUMNS = (
    "id", "conversation_id", "role", "content", "created_at",
    "task_id", "generate_status", "deleted", "plugins", "structured_result",
)
_MSG_COLS = ", ".join(CHAT_MESSAGE_COLUMNS)
_MSG_BASE_INSERT_COLUMNS = ("conversation_id", "role", "content", "plugins", "structured_result")
_MSG_TASK_INSERT_COLUMNS = (
    "conversation_id", "role", "content", "task_id", "generate_status",
    "plugins", "structured_result")


def _insert_sql(table: str, columns: tuple) -> str:
    cols = ", ".join(columns)
    marks = ",".join("?" * len(columns))
    return f"INSERT INTO {table} ({cols}) VALUES ({marks})"

_A2A_FAILED_DISPATCH_LIKE_PRED = (
    "result LIKE '%[dispatch_failed]%' OR result LIKE '%[a2a_dispatch_failed]%' "
    "OR result LIKE '%[a2a_dispatch_exception]%' "
    "OR result LIKE '%[a2a_queue_dispatch_failed]%' "
    "OR result LIKE '%[a2a_queue_dispatch_exception]%' "
    "OR result LIKE '%排队超时%' OR result LIKE '%队列超时%' "
    "OR result LIKE '%未被认领%' OR result LIKE '%queue_timeout%' "
    "OR result LIKE '%unclaimed%'")

_ANY_QUERIES: dict[str, str] = {
    "runtime_node_policy_metrics_rows": (
        "SELECT m.credential_id, rc.device_name, rc.name, m.metric_key,"
        " m.metric_value, rc.last_seen_at"
        " FROM grape_t_node_metrics m"
        " JOIN runtime_credentials rc ON rc.id = m.credential_id"
        " WHERE rc.status != 'revoked' AND m.metric_key LIKE 'policy_%'"),
    "agent_runtimes_34b97d": (
        "SELECT name, status, healthy FROM agent_runtimes "
        "WHERE status='online' AND healthy=1 "
        "ORDER BY CASE name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END "
        "LIMIT 1"),
    "agent_runtimes_total_count": "SELECT COUNT(*) FROM agent_runtimes",
    "runtime_last_seen_online": (
        "SELECT last_seen_at FROM agent_runtimes WHERE id=? AND status='online'"),
    'chat_session_by_repo': 'SELECT id, event_history, runtime_session_id, status FROM chat_agent_session WHERE repo_key=?',
    'chat_session_insert': (
        "INSERT INTO chat_agent_session (id, repo_key, source, repository, status, event_history, "
        "created_at, last_active_at) VALUES (?,?,?,?,?,?,?,?)"),
    'chat_session_history_reset': 'UPDATE chat_agent_session SET event_history=? WHERE id=?',
    'chat_session_set_status': 'UPDATE chat_agent_session SET status=? WHERE id=?',
    'chat_session_update_state': (
        "UPDATE chat_agent_session SET event_history=?, status=?, runtime_session_id=?, "
        "last_active_at=? WHERE id=?"),
    'chat_session_update_state_noreid': (
        "UPDATE chat_agent_session SET event_history=?, status=?, last_active_at=? WHERE id=?"),
    'chat_config_row_canonical': (
        "SELECT id, runtime_id, skill, skill_id, COALESCE(engine_uid,'') FROM chat_agent_session "
        "WHERE id=? AND user_id=? AND (repo_key='' OR repo_key IS NULL)"),
    'chat_config_row_canonical_legacy': (
        "SELECT id, runtime_id, skill, skill_id FROM chat_agent_session "
        "WHERE id=? AND user_id=? AND (repo_key='' OR repo_key IS NULL)"),
    'chat_config_rows_by_user': (
        "SELECT id, runtime_id, skill, skill_id, COALESCE(engine_uid,'') FROM chat_agent_session "
        "WHERE user_id=? AND (repo_key='' OR repo_key IS NULL) "
        "ORDER BY last_active_at DESC, id DESC"),
    'chat_config_rows_by_user_legacy': (
        "SELECT id, runtime_id, skill, skill_id FROM chat_agent_session "
        "WHERE user_id=? AND (repo_key='' OR repo_key IS NULL) "
        "ORDER BY last_active_at DESC, id DESC"),
    'agent_runtime_name_by_uid': "SELECT name FROM agent_runtimes WHERE engine_uid=?",
    'agent_runtime_row_by_uid': "SELECT id, name FROM agent_runtimes WHERE engine_uid=?",
    # Issue #6913：声明插件 reconcile/信号比对需要的期望插件与角色标签（任意拓扑）。
    'agent_runtimes_plugin_state': (
        "SELECT desired_plugins, agent_tags FROM agent_runtimes WHERE id=?"),
    # Issue #4045：读路径 uid 重解析命中后回写配置行的 runtime_id。
    # CAS：带观测到的旧 runtime_id 守卫，防覆盖用户并发 upsert 写入的新值（0 行即放弃）。
    'chat_config_runtime_id_backfill': (
        "UPDATE chat_agent_session SET runtime_id=? WHERE id=? AND runtime_id=?"),
    'chat_config_upsert_uid': (
        "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, engine_uid, skill, "
        "skill_id, plugins, created_at, last_active_at) "
        "VALUES (?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))"),
    'chat_config_delete_others': (
        "DELETE FROM chat_agent_session WHERE user_id=? AND (repo_key='' OR repo_key IS NULL) AND id!=?"),
    'chat_config_upsert_uid_legacy': (
        "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, engine_uid, skill, "
        "skill_id, created_at, last_active_at) "
        "VALUES (?,?,?,?,?,?,?,datetime('now'),datetime('now'))"),
    'chat_config_upsert_plugins': (
        "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, skill, "
        "skill_id, plugins, created_at, last_active_at) "
        "VALUES (?,?,?,?,?,?,?,datetime('now'),datetime('now'))"),
    'chat_config_upsert': (
        "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, skill, "
        "skill_id, plugins, created_at, last_active_at) "
        "VALUES (?,?,?,?,?,?,?,datetime('now'),datetime('now'))"),
    'chat_config_plugins_by_row': (
        "SELECT plugins FROM chat_agent_session WHERE id=?"),
    'plugin_known_names': (
        "SELECT name FROM grape_t_plugin WHERE status='active' "
        "UNION SELECT name FROM grape_t_plugin_registry WHERE status='installed'"),
    'conversation_insert': (
        "INSERT INTO chat_conversations (id, user_id, agent_session_id, runtime_session_id, "
        "repo_key, im_channel_id, title, user_gitcode_token, conv_type, issue_number) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)"),
    'conversations_by_user_repo': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE user_id=? AND repo_key=? AND deleted_at IS NULL "
        "ORDER BY updated_at DESC LIMIT ?"),
    'conversations_by_user': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE user_id=? AND deleted_at IS NULL "
        "ORDER BY updated_at DESC LIMIT ?"),
    'conversation_by_repo_issue_type': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE user_id=? AND repo_key=? AND issue_number=? AND conv_type=? "
        "AND deleted_at IS NULL LIMIT 1"),
    'conversation_deleted_by_repo_issue': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE user_id=? AND repo_key=? AND issue_number=? AND deleted_at IS NOT NULL LIMIT 1"),
    'conversation_by_id': f"SELECT {_CONV_COLS_SQL} FROM chat_conversations WHERE id=?",
    'conversation_by_im_user': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations WHERE im_channel_id=? AND user_id=? "
        "ORDER BY updated_at DESC LIMIT 1"),
    'conversation_by_im': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations WHERE im_channel_id=? "
        "ORDER BY updated_at DESC LIMIT 1"),
    'conversation_brief': (
        "SELECT user_id, repo_key, conv_type, issue_number FROM chat_conversations WHERE id=?"),
    'conversation_owner': 'SELECT user_id FROM chat_conversations WHERE id=?',
    'conversation_touch': "UPDATE chat_conversations SET updated_at=datetime('now') WHERE id=?",
    'conversation_delete_by_im': 'DELETE FROM chat_conversations WHERE im_channel_id=?',
    'conversation_clear_im_channel': (
        "UPDATE chat_conversations SET im_channel_id='' WHERE im_channel_id=? AND id!=?"),
    'conversation_set_im_channel': "UPDATE chat_conversations SET im_channel_id=? WHERE id=?",
    'conversation_soft_delete': (
        "UPDATE chat_conversations SET "
        "deleted_at=datetime('now'), deleted_by=?, "
        "im_channel_id='', "
        "conv_type=CASE WHEN conv_type='task' THEN 'deleted' ELSE conv_type END, "
        "updated_at=datetime('now') "
        "WHERE id=? AND deleted_at IS NULL"),
    'message_insert_with_task': _insert_sql("chat_messages", _MSG_TASK_INSERT_COLUMNS),
    'message_insert': _insert_sql("chat_messages", _MSG_BASE_INSERT_COLUMNS),
    'message_by_id': f"SELECT {_MSG_COLS} FROM chat_messages WHERE id=?",
    'message_recall': 'UPDATE chat_messages SET deleted=1 WHERE id=? AND deleted=0',
    'runtime_credential_type_by_id': "SELECT cred_type FROM runtime_credentials WHERE id=?",
    'active_sandbox_credentials_by_owner':
        "SELECT id FROM runtime_credentials WHERE owner_name=? AND cred_type='sandbox' "
        "AND platform=? AND status='active'",
    'active_sandbox_credentials_personal':
        "SELECT id FROM runtime_credentials WHERE owner_name=? AND cred_type='sandbox' "
        "AND platform=? AND status='active' AND COALESCE(scope,'') IN ('user','') "
        "ORDER BY id DESC",
    'active_sandbox_credentials_repo':
        "SELECT id FROM runtime_credentials WHERE owner_name=? AND cred_type='sandbox' "
        "AND platform=? AND status='active' AND scope='repo' ORDER BY id DESC",
    'runtime_credential_owner_by_id':
        "SELECT owner_name FROM runtime_credentials WHERE id=?",
    'runtime_credential_id_by_uid':
        "SELECT id FROM runtime_credentials WHERE credential_uid=?",
    'runtime_credential_delete_by_uid':
        "DELETE FROM runtime_credentials WHERE credential_uid=?",
    'runtime_credential_brief_by_id':
        "SELECT name, scope FROM runtime_credentials WHERE id=?",
    'sandbox_provider_cred_brief_map': (
        "SELECT id, name, scope, owner_name, owner_id, repo_key FROM runtime_credentials"),
    'runtime_credential_owner_name_by_id': "SELECT owner_name FROM runtime_credentials WHERE id=?",
    'runtime_credential_scope_by_token': (
        "SELECT id, scope FROM runtime_credentials WHERE token_hash=? AND status='active'"),
    'runtime_credential_row_by_hash': (
        "SELECT id, name, device_name, status FROM runtime_credentials WHERE token_hash=?"),
    'runtime_credential_revoke_fields': (
        "SELECT token_hash, name, device_name, owner_name, org_id, scope, owner_id, repo_key "
        "FROM runtime_credentials WHERE id=?"),
    'runtime_credential_all_ids': "SELECT id FROM runtime_credentials",
    'runtime_credential_uid_by_id': "SELECT credential_uid FROM runtime_credentials WHERE id=?",
    'runtime_credential_status_seen_by_id':
        "SELECT status, last_seen_at FROM runtime_credentials WHERE id=?",
    'runtime_credential_id_uid_pairs': "SELECT id, credential_uid FROM runtime_credentials",

    'agent_runtime_online_by_cred': "SELECT 1 FROM agent_runtimes WHERE credential_id=? AND status='online' LIMIT 1",
    'chat_local_engines': (
        "SELECT id, name, version, COALESCE(host_name,'') FROM agent_runtimes "
        "WHERE credential_id=0 AND installed=1 AND healthy=1 ORDER BY id"),
    'chat_user_engines': (
        "SELECT ar.id, ar.name, ar.version, rc.device_name, rc.owner_name, rc.id "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE rc.scope = 'user' AND rc.status='active' AND rc.owner_name = ?"),
    'chat_engine_by_id': (
        "SELECT ar.name, ar.version, rc.device_name, rc.owner_name, ar.credential_id, rc.scope "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id "
        "WHERE ar.id=?"),
    'chat_engine_uid_by_id': (
        "SELECT COALESCE(engine_uid,'') FROM agent_runtimes WHERE id=?"),
    'chat_local_engines_legacy': (
        "SELECT id, name, version, COALESCE(host_name,'') FROM agent_runtimes "
        "WHERE credential_id=0 AND installed=1 AND healthy=1 ORDER BY id"),
    'chat_user_engines_legacy': (
        "SELECT ar.id, ar.name, ar.version, rc.device_name, rc.owner_name, rc.id "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id "
        "WHERE rc.scope='user' AND rc.status='active' AND rc.owner_name = ?"),
    'chat_skill_id_scope': (
        "SELECT id FROM skill WHERE skill_name=? AND scope=? AND is_active=1 LIMIT 1"),
    'chat_skill_id_scope_owner': (
        "SELECT id FROM skill WHERE skill_name=? AND scope=? AND owner_id=? "
        "AND is_active=1 LIMIT 1"),
    'chat_skills_all': (
        "SELECT skill_name, display_name, description, skill_path, scope, COALESCE(owner_id,'') "
        "FROM skill WHERE is_active=1 AND agent_type='chat' ORDER BY scope, skill_name"),
    'chat_skill_scope_by_id': 'SELECT scope FROM skill WHERE id=? AND is_active=1',
    'messages_by_task': (
        # 列序固定（tests/arch/test_chat_domain_reads.py 守）：前 5 列
        # 0=id 1=role 2=generate_status 3=content 4=conversation_id 不变，
        # 5=created_at 6=structured_result 仅追加。
        "SELECT id, role, generate_status, content, conversation_id, created_at, structured_result "
        "FROM chat_messages WHERE task_id=? ORDER BY id"),
    'message_recall_by_task': (
        "UPDATE chat_messages SET deleted=1 WHERE task_id=? "
        "AND role IN ('agent','assistant') AND deleted=0"),
    'message_user_deleted': (
        "SELECT deleted FROM chat_messages WHERE task_id=? AND role='user' "
        "ORDER BY id DESC LIMIT 1"),
    'message_user_state': (
        "SELECT deleted, generate_status FROM chat_messages WHERE task_id=? AND role='user' "
        "ORDER BY id DESC LIMIT 1"),
    'message_user_stop_by_task': (
        "UPDATE chat_messages SET generate_status=4 "
        "WHERE task_id=? AND role='user' AND deleted=0 AND generate_status=1 "
        "AND NOT EXISTS (SELECT 1 FROM (SELECT task_id, role, generate_status FROM chat_messages) m "
        "WHERE m.task_id=? AND m.role IN ('agent','assistant') "
        "AND m.generate_status IN (2,3))"),
    'messages_page_before': (
        f"SELECT {_MSG_COLS} FROM chat_messages WHERE conversation_id=? AND id<? "
        "AND deleted=0 ORDER BY id DESC LIMIT ?"),
    'messages_page': (
        f"SELECT {_MSG_COLS} FROM chat_messages WHERE conversation_id=? "
        "AND deleted=0 ORDER BY id DESC LIMIT ?"),
    'messages_delete_by_conversation': 'DELETE FROM chat_messages WHERE conversation_id=?',
    'repo_im_delete_by_app': 'DELETE FROM repo_im_group_binding WHERE im_app_id=?',
    'bot_seen_delete_by_app': 'DELETE FROM bot_seen_messages WHERE app_id=?',
    'repo_im_flags_latest': (
        'SELECT auto_impl_enabled, notify_enabled FROM repo_im_group_binding '
        'ORDER BY id DESC LIMIT 1'),
    'repo_im_set_notifications': (
        'UPDATE repo_im_group_binding SET auto_impl_enabled=?, notify_enabled=?'),
    'repo_im_auto_impl': 'SELECT auto_impl_enabled FROM repo_im_group_binding WHERE repo_key=?',
    'repo_im_set_auto_impl': (
        'UPDATE repo_im_group_binding SET auto_impl_enabled=? WHERE repo_key=?'),
    'repo_im_notify': 'SELECT notify_enabled FROM repo_im_group_binding WHERE repo_key=?',
    'repo_im_set_notify': 'UPDATE repo_im_group_binding SET notify_enabled=? WHERE repo_key=?',
    'repo_im_binding_upsert': (
        "INSERT INTO repo_im_group_binding (im_provider, im_chat_id, repo_key, source, bind_by, "
        "im_app_id) VALUES ('feishu',?,?,?,?,?) "
        "ON CONFLICT(im_provider, im_chat_id, im_app_id) DO UPDATE SET "
        "repo_key=excluded.repo_key, source=excluded.source, bind_by=excluded.bind_by, "
        "im_app_id=excluded.im_app_id"),
    'issue_processing_by_conversation': (
        "UPDATE issue SET status='processing' WHERE conversation_id=? AND user_id=? "
        "AND status='active'"),
    'issue_processing_by_number': (
        "UPDATE issue SET status='processing' WHERE repo_key=? AND issue_number=? AND user_id=? "
        "AND status='active'"),
    'issue_clear_conversation_ref': (
        "UPDATE issue SET conversation_id='' WHERE conversation_id=?"),
    'agent_type_enable': 'SELECT enable FROM agent_type WHERE agent_type=?',
    'devops_agent_session_row': 'SELECT id, runtime_session_id, status, last_active_at, enable, engine_uid FROM devops_agent_session WHERE repo_key=? AND agent_type=?',
    'devops_agent_session_row_legacy': 'SELECT id, runtime_session_id, status, last_active_at, enable FROM devops_agent_session WHERE repo_key=? AND agent_type=?',
    'devops_agent_sessions_by_repo': 'SELECT id, agent_type, runtime_id, runtime_session_id, status, last_active_at, enable FROM devops_agent_session WHERE repo_key=? ORDER BY agent_type',
    'devops_agent_session_insert': "INSERT OR IGNORE INTO devops_agent_session (id, repo_key, agent_type, runtime_id, skill, skill_id, repo_gitcode_token, status, enable, subscribe_events, last_active_at) VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))",
    'devops_agent_session_delete_by_repo_agent': 'DELETE FROM devops_agent_session WHERE repo_key=? AND agent_type=?',
    'devops_agent_session_delete_by_repo': 'DELETE FROM devops_agent_session WHERE repo_key=?',
    "conversation_delete_by_im_channel": (
        "DELETE FROM chat_conversations WHERE im_channel_id=?"),
    "vod_conversation_delete_by_session": (
        "DELETE FROM vod_conversations WHERE agent_session_id=?"),
    "devops_agent_session_insert_vod": (
        "INSERT OR IGNORE INTO devops_agent_session "
        "(id, repo_key, agent_type, status, last_active_at) "
        "VALUES (?,?,'vod',?,datetime('now'))"),
    "user_purge_agent_tasks": "DELETE FROM agent_tasks WHERE user_id=?",
    "user_purge_chat_agent_session": "DELETE FROM chat_agent_session WHERE user_id=?",
    "user_purge_chat_conversations": "DELETE FROM chat_conversations WHERE user_id=?",
    "user_purge_issue": "DELETE FROM issue WHERE user_id=?",
    'agent_runtime_engine_uid_by_id': 'SELECT engine_uid FROM agent_runtimes WHERE id=?',
    'agent_runtime_snapshot_by_id': 'SELECT engine_uid, COALESCE(display_name, name), name FROM agent_runtimes WHERE id=?',
    'devops_agent_session_insert_uid': "INSERT OR IGNORE INTO devops_agent_session (id, repo_key, agent_type, runtime_id, engine_uid, skill, skill_id, repo_gitcode_token, status, enable, subscribe_events, last_active_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
    'agent_runtime_name_by_id': 'SELECT name FROM agent_runtimes WHERE id=?',
    'issue_card_row': 'SELECT stage, owner_agent, a2a_seq, updated_at, assignee, scene_id, scene_user_id, parent_issue_id, is_subtask_mode, allow_scene_override, carried_context, status FROM issue WHERE repo_key=? AND issue_number=?',
    'issue_carried_context_row': 'SELECT carried_context FROM issue WHERE repo_key=? AND issue_number=?',
    'issue_owner_context_row': 'SELECT user_id, org_id FROM issue WHERE repo_key=? AND issue_number=?',
    'issue_card_exists': 'SELECT id FROM issue WHERE repo_key=? AND issue_number=?',
    'issue_other_repo_by_number': (
        'SELECT repo_key FROM issue WHERE issue_number=? AND repo_key<>? '
        'AND substr(repo_key, 1, ?) = ? LIMIT 1'),
    'autopilot_execution_brief': 'SELECT id, task_id FROM autopilot_executions WHERE id=?',
    'autopilot_execution_findings': (
        'SELECT task_id, findings_json FROM autopilot_executions WHERE id=?'),
    'issue_card_ensure_insert_plain': (
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, stage, title, task_description, created_by) "
        "VALUES (?,?,?,?,'active',?,?,?,?)"),
    'issue_state_legacy_row': 'SELECT id, stage, owner_agent, a2a_seq, updated_at, assignee, scene_id, scene_user_id, parent_issue_id, is_subtask_mode, allow_scene_override FROM issue_state WHERE repo_key=? AND issue_id=?',
    'issue_children_by_parent': 'SELECT issue_number, stage, owner_agent FROM issue WHERE repo_key=? AND parent_issue_id=? ORDER BY issue_number',
    'issue_release_children': "SELECT id, issue_number, title, status, stage, release_candidate_sha, release_target_env, release_evidence_ref, release_result, release_failure_reason, release_approved_by, release_approved_at, created_at, completed_at FROM issue WHERE repo_key=? AND parent_issue_number=? AND release_target_env != '' ORDER BY id DESC",
    'issue_status_sync': "UPDATE issue SET status=? WHERE repo_key=? AND issue_number=? AND status NOT IN ('completed','cancelled','awaiting_input','pending_review','failed')",
    'issue_status_stage_write': "UPDATE issue SET status=COALESCE(?, status), stage=COALESCE(?, stage), owner_agent=COALESCE(NULLIF(?,''), owner_agent), completed_at=CASE WHEN ?=1 THEN NULL WHEN ? IN ('completed','cancelled') THEN datetime('now') ELSE completed_at END, completed_reason=CASE WHEN ?=1 THEN NULL WHEN ? IN ('completed','cancelled') AND ? IS NOT NULL THEN ? ELSE completed_reason END, updated_at=datetime('now') WHERE repo_key=? AND issue_number=?",
    'issue_status_stage_write_guarded': "UPDATE issue SET status=COALESCE(?, status), stage=COALESCE(?, stage), owner_agent=COALESCE(NULLIF(?,''), owner_agent), completed_at=CASE WHEN ?=1 THEN NULL WHEN ? IN ('completed','cancelled') THEN datetime('now') ELSE completed_at END, completed_reason=CASE WHEN ?=1 THEN NULL WHEN ? IN ('completed','cancelled') AND ? IS NOT NULL THEN ? ELSE completed_reason END, updated_at=datetime('now') WHERE repo_key=? AND issue_number=? AND status=?",
    'issue_gate_state_row': 'SELECT status, stage, completed_at FROM issue WHERE repo_key=? AND issue_number=?',
    'issue_agent_session_row': 'SELECT id, runtime_session_id, status, last_active_at, session_engine FROM issue_agent_session WHERE repo_key=? AND agent_type=? AND issue_id=?',
    'issue_agent_session_insert': 'INSERT INTO issue_agent_session (id, repo_key, agent_type, issue_id, runtime_session_id, session_engine, status, last_active_at) VALUES (?,?,?,?,?,?,?,?)',
    'issue_agent_sessions_by_repo': 'SELECT id, repo_key, agent_type, issue_id, runtime_session_id, status, last_active_at, created_at FROM issue_agent_session WHERE repo_key=? ORDER BY last_active_at DESC',
    'issue_agent_sessions_by_repo_agent': 'SELECT id, repo_key, agent_type, issue_id, runtime_session_id, status, last_active_at, created_at FROM issue_agent_session WHERE repo_key=? AND agent_type=? ORDER BY last_active_at DESC',
    'issue_agent_session_delete_by_repo': 'DELETE FROM issue_agent_session WHERE repo_key=?',
    "meta_value": "SELECT value FROM meta WHERE key=?",
    "meta_count": "SELECT COUNT(*) FROM meta WHERE key=?",
    "devops_agent_session_repo_token": (
        "SELECT repo_gitcode_token FROM devops_agent_session "
        "WHERE repo_key=? AND repo_gitcode_token IS NOT NULL AND repo_gitcode_token!='' LIMIT 1"),
    "scene_categories_active": (
        "SELECT id, name, slug, icon, order_num FROM scene_category "
        "WHERE is_active=1 ORDER BY order_num"),
    "scene_category_row": "SELECT id, name, slug, icon FROM scene_category WHERE id=?",
    "runtime_credentials_all": (
        "SELECT id, name, device_name, scope, owner_id, owner_name, status, last_seen_at, "
        "last_ip, repo_key, org_id, spec, cred_type, platform, max_concurrent "
        "FROM runtime_credentials"),
    "runtime_credentials_active_ids": (
        "SELECT id FROM runtime_credentials WHERE status='active' ORDER BY id DESC"),
    "runtime_credentials_list": (
        "SELECT id, name, device_name, scope, owner_id, owner_name, status, last_seen_at, "
        "created_at, repo_key, max_concurrent FROM runtime_credentials ORDER BY id DESC"),
    "runtime_credentials_by_org": (
        "SELECT id, name, device_name, scope, owner_id, owner_name, status, last_seen_at, "
        "created_at, repo_key, max_concurrent FROM runtime_credentials "
        "WHERE org_id=? ORDER BY id DESC"),
    "runtime_credential_exists": "SELECT id FROM runtime_credentials WHERE id=?",
    "runtime_credential_name_status": "SELECT name, status FROM runtime_credentials WHERE id=?",
    # 本机指标上报（api/server_tasks.py 的 insight 进程 15s 心跳）：
    # 原实现在 insight 进程库里直查/直写 runtime 表 → 三库拓扑 1146 被 except 吞成
    # 「register/upload failed」，本机 device 常量从未登记也从未刷新。
    "runtime_credential_device_id": (
        "SELECT id FROM runtime_credentials WHERE device_name=? AND scope='global' AND status='active' ORDER BY id LIMIT 1"),
    "runtime_credential_device_any_row": (
        "SELECT id, status FROM runtime_credentials WHERE device_name=? AND scope='global' "
        "ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, id LIMIT 1"),
    "runtime_credential_register_device": (
        "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, status, last_ip) "
        "VALUES (?, ?, ?, 'global', 'active', ?)"),
    "runtime_credential_touch_device": (
        "UPDATE runtime_credentials SET last_seen_at=?, last_ip=?, cpu_percent=?, "
        "memory_percent=?, disk_percent=?, tmp_percent=?, bandwidth_percent=?, "
        "bandwidth_mbps=?, load_avg=? WHERE device_name=? AND scope='global'"),
    "runtime_credential_lifecycle_rows": (
        "SELECT id, last_seen_at, device_state FROM runtime_credentials"
        " WHERE status != 'revoked' AND last_seen_at IS NOT NULL AND last_seen_at != ''"),
    "runtime_credential_set_device_state": (
        "UPDATE runtime_credentials SET device_state=?, device_state_at=?"
        " WHERE id=? AND COALESCE(device_state, 'active')=? AND last_seen_at=?"
        " AND status != 'revoked'"),
    "runtime_credential_owner_status": (
        "SELECT owner_name, status FROM runtime_credentials WHERE id=?"),
    "runtime_credential_max_concurrent": (
        "SELECT COALESCE(max_concurrent, 0) FROM runtime_credentials WHERE id=?"),
    "runtime_credential_scope_owner_status": (
        "SELECT scope, owner_name, status, COALESCE(org_id,'') FROM runtime_credentials WHERE id=?"),
    "runtime_credential_owner_name": "SELECT owner_name FROM runtime_credentials WHERE id=?",
    "runtime_credentials_worker_active": (
        "SELECT id, name, device_name, scope, owner_name, status, cred_type, platform, "
        "last_seen_at, COALESCE(credential_uid,''), COALESCE(owner_id,'') "
        "FROM runtime_credentials WHERE status='active' ORDER BY id"),
    "runtime_counts_by_credential": (
        "SELECT credential_id, COUNT(*) FROM agent_runtimes "
        "WHERE credential_id IS NOT NULL AND credential_id > 0 GROUP BY credential_id"),
    "runtime_credential_merge_reassign": (
        "UPDATE agent_runtimes SET credential_id=?, scope=?, owner_id=?, "
        "credential_uid=? WHERE credential_id=?"),
    "runtime_credential_merge_drop_links": (
        "DELETE FROM grape_t_runtime_credential_repos WHERE credential_id=?"),
    "runtime_credential_merge_drop_worker": (
        "DELETE FROM runtime_credentials WHERE id=? AND COALESCE(cred_type,'worker')='worker'"),
    "sandbox_mark_expired_kill_failed_lost": (
        "UPDATE grape_t_cloud_sandboxes SET state='lost' "
        "WHERE state='kill_failed' AND "
        "COALESCE(NULLIF(observed_at,''), NULLIF(last_refresh_at,''), created_at) < ?"),
    "sandbox_purge_terminal": (
        "DELETE FROM grape_t_cloud_sandboxes WHERE state IN "
        "('killed','lost','stale','orphaned','setup_failed','kill_failed') AND "
        "COALESCE(NULLIF(observed_at,''), NULLIF(last_refresh_at,''), created_at) < ?"),
    "sandbox_expired_terminal_by_provider": (
        "SELECT COALESCE(provider,''), COUNT(*) FROM grape_t_cloud_sandboxes "
        "WHERE state IN ('killed','lost','stale','orphaned','setup_failed','kill_failed') AND "
        "COALESCE(NULLIF(observed_at,''), NULLIF(last_refresh_at,''), created_at) < ? "
        "GROUP BY COALESCE(provider,'')"),
    "sandbox_expired_terminal_samples": (
        "SELECT id, COALESCE(provider,'') FROM grape_t_cloud_sandboxes "
        "WHERE state IN ('killed','lost','stale','orphaned','setup_failed','kill_failed') AND "
        "COALESCE(NULLIF(observed_at,''), NULLIF(last_refresh_at,''), created_at) < ? "
        "ORDER BY id LIMIT 5"),
    "runtimes_by_credential_full": (
        "SELECT id, name, version, healthy, installed, status, last_seen_at, local_skills, "
        "skill_scan_result, worker_version, scene_tags, alias, detached_from_scenes_at, "
        "runtime_info FROM agent_runtimes WHERE credential_id=?"),
    "runtime_exists_any": "SELECT 1 FROM agent_runtimes WHERE id=?",
    "runtime_visibility_any": (
        "SELECT COALESCE(ar.credential_id,0), COALESCE(ar.scope,''), "
        "COALESCE(ar.owner_id,''), COALESCE(ar.repo_key,''), "
        "COALESCE(rc.scope,''), COALESCE(rc.owner_id,''), "
        "COALESCE(rc.owner_name,''), COALESCE(rc.repo_key,'') "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc "
        "ON rc.id = ar.credential_id WHERE ar.id=?"),
    "runtime_credential_ref_any": "SELECT credential_id FROM agent_runtimes WHERE id=?",
    "runtime_credential_owner_org_any": (
        "SELECT COALESCE(owner_name,''), COALESCE(org_id,'') FROM runtime_credentials WHERE id=?"),
    "runtimes_for_instance_scan": (
        "SELECT ar.id, ar.name, ar.credential_id, rc.device_name, rc.status "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "ORDER BY CASE WHEN ar.credential_id = 0 OR rc.status IS NULL OR rc.status = 'active' "
        "THEN 0 ELSE 1 END, ar.id"),
    "runtimes_for_instance_scan_scope": (
        "SELECT ar.id, ar.name, ar.credential_id, rc.device_name, rc.status "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE ar.scope = ? "
        "ORDER BY CASE WHEN ar.credential_id = 0 OR rc.status IS NULL OR rc.status = 'active' "
        "THEN 0 ELSE 1 END, ar.id"),
    "runtime_credential_id": "SELECT credential_id FROM agent_runtimes WHERE id=?",
    "runtime_credential_scope": "SELECT scope FROM runtime_credentials WHERE id=?",
    "runtime_credentials_scope_owner": (
        "SELECT scope, owner_name FROM runtime_credentials WHERE id=?"),
    "runtime_credentials_name_device": (
        "SELECT name, device_name FROM runtime_credentials WHERE id=?"),
    "skill_exists_active": "SELECT 1 FROM skill WHERE id=? AND is_active=1",
    "skill_scope_exact": (
        "SELECT id, skill_name, display_name, description, agent_type, category_id, "
        "scope, owner_id, created_by FROM skill "
        "WHERE is_active=1 AND scope IN ('official','repo','user') "
        "AND (skill_name=? OR display_name=?) "
        "ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, skill_name"),
    "skill_scope_all": (
        "SELECT id, skill_name, display_name, description, agent_type, category_id, "
        "scope, owner_id, created_by FROM skill "
        "WHERE is_active=1 AND scope IN ('official','repo','user') "
        "ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, "
        "agent_type, skill_name"),
    "skill_official_summary_rows": (
        "SELECT id, skill_name, description, summary FROM skill "
        "WHERE is_active=1 AND scope='official' ORDER BY agent_type, skill_name"),
    "skill_detail_by_id": (
        "SELECT skill_name, display_name, description, agent_type, skill_path, scope, owner_id, id, "
        "is_featured, like_count, sub_scene, category_id, cat_l1_id, cat_l2_id, tags "
        "FROM skill WHERE id=? AND is_active=1"),
    "skill_detail_by_name": (
        "SELECT skill_name, display_name, description, agent_type, skill_path, scope, owner_id, id, "
        "is_featured, like_count, sub_scene, category_id, cat_l1_id, cat_l2_id, tags "
        "FROM skill WHERE skill_name=? AND is_active=1 "
        "AND (scope='official' OR (scope='user' AND owner_id=?) OR scope='repo') "
        "ORDER BY CASE scope WHEN 'user' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, id DESC LIMIT 1"),
    "skill_path_owner_scope": (
        "SELECT skill_name, owner_id, skill_path, scope FROM skill WHERE id=? AND is_active=1"),
    "skill_meta_row": (
        "SELECT skill_name, scope, owner_id, agent_type, category_id, "
        "cat_l1_id, cat_l2_id, tags FROM skill WHERE id=? AND is_active=1"),
    "skill_overview_candidates": (
        "SELECT id, skill_name, scope, owner_id, description, summary, intro_override, "
        "tags, custom_vars, cat_l1_id, cat_l2_id, agent_type, skill_path FROM skill "
        "WHERE is_active=1 ORDER BY scope, agent_type, skill_name"),
    "skill_created_by": "SELECT created_by FROM skill WHERE id=? AND is_active=1",
    "skill_name_path": "SELECT skill_name, skill_path FROM skill WHERE id=? AND is_active=1",
    "skill_repo_full_row": (
        "SELECT id, skill_name, agent_type, description, scope, owner_id, file_path, category_id "
        "FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? AND is_active=1 LIMIT 1"),
    "skill_name_path_scope": (
        "SELECT skill_name, skill_path, scope FROM skill WHERE id=? AND is_active=1"),
    "skill_display_name_by_id": (
        "SELECT display_name FROM skill WHERE id=? AND is_active=1"),
    "skill_display_name_by_scope": (
        "SELECT display_name FROM skill WHERE skill_name=? AND scope=? AND owner_id=? "
        "AND is_active=1 LIMIT 1"),
    "skill_active_display_rows": (
        "SELECT skill_name, display_name, scope, owner_id FROM skill WHERE is_active=1"),
    "skill_agent_type_by_priority": (
        "SELECT agent_type FROM skill WHERE skill_name=? AND is_active=1 "
        "ORDER BY CASE WHEN scope='repo' AND owner_id=? THEN 0 "
        "WHEN scope='official' THEN 1 WHEN scope='repo' THEN 2 ELSE 3 END "
        "LIMIT 1"),
    "skill_rebind_candidates": (
        "SELECT id, skill_name, scope, agent_type FROM skill "
        "WHERE is_active=1 AND skill_name<>? AND "
        "((scope='repo' AND owner_id=?) OR scope='official') "
        "ORDER BY CASE scope WHEN 'repo' THEN 0 ELSE 1 END, skill_name LIMIT ?"),
    "skill_rebind_candidates_typed": (
        "SELECT id, skill_name, scope, agent_type FROM skill "
        "WHERE is_active=1 AND skill_name<>? AND "
        "((scope='repo' AND owner_id=?) OR scope='official') AND agent_type=? "
        "ORDER BY CASE scope WHEN 'repo' THEN 0 ELSE 1 END, skill_name LIMIT ?"),
    "devops_session_vod_id": (
        "SELECT id FROM devops_agent_session WHERE repo_key=? AND agent_type='vod'"),
    "agent_type_all": (
        "SELECT agent_type, display_name, description, default_runtime_id, icon, order_num, "
        "enable FROM agent_type ORDER BY order_num, agent_type"),
    "agent_type_row": (
        "SELECT agent_type, display_name, description, default_runtime_id, icon, order_num, "
        "enable FROM agent_type WHERE agent_type=?"),
    "runtime_name_cred": "SELECT name, credential_id FROM agent_runtimes WHERE id=?",
    "credential_device_name": "SELECT device_name FROM runtime_credentials WHERE id=?",
    "credential_name": "SELECT name FROM runtime_credentials WHERE id=?",
    "runtime_host_name": "SELECT host_name FROM agent_runtimes WHERE id=?",
    "skill_scope_by_id": "SELECT scope FROM skill WHERE id=? AND is_active=1",
    "skill_id_by_name_scope": (
        "SELECT id FROM skill WHERE skill_name=? AND scope=? AND is_active=1 LIMIT 1"),
    "vod_conv_rows_by_session": (
        "SELECT vc.im_chat_id, vc.im_channel_name, vc.runtime_session_id, vc.status, "
        "vc.last_active_at FROM vod_conversations vc WHERE vc.agent_session_id=? "
        "ORDER BY vc.last_active_at DESC"),
    "devops_session_reset_runtime_session": (
        "UPDATE devops_agent_session SET runtime_session_id='' WHERE repo_key=? AND agent_type=?"),
    "skill_resolve_preferred": (
        "SELECT id, skill_name, scope FROM skill WHERE skill_name=? AND is_active=1 "
        "ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END LIMIT 1"),
    "event_routing_payload": (
        "SELECT repo_key, issue_id, payload FROM events WHERE seq=? LIMIT 1"),
    "event_feedback_row": (
        "SELECT seq, repo_key, issue_id, agent_type, status, runtime, result "
        "FROM events WHERE seq=?"),
    "issue_id_by_repo_number": _ISSUE_ID_BY_REPO_NUMBER_SQL_Q,
    "task_latest_by_event": (
        "SELECT id, status, runtime_id, exit_code, started_at, completed_at, "
        "result_text, skill FROM agent_tasks WHERE event_seq=? "
        "ORDER BY created_at DESC LIMIT 1"),
    "task_brief_row": (
        "SELECT event_seq, agent_type, skill, runtime_id, repo_key "
        "FROM agent_tasks WHERE id=? LIMIT 1"),
    "task_attribution_by_id": (
        "SELECT repo_key, agent_type, runtime_id, user_id, issue_id "
        "FROM agent_tasks WHERE id=?"),
    "devops_session_runtime_id_by_repo_agent": (
        "SELECT runtime_id FROM devops_agent_session "
        "WHERE repo_key=? AND agent_type=? AND runtime_id>0 LIMIT 1"),
    "runtime_engine_attribution": (
        "SELECT ar.name, ar.credential_id, COALESCE(rc.device_name,''), "
        "COALESCE(rc.last_ip,''), COALESCE(ar.provider,'') "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc "
        "ON rc.id=ar.credential_id WHERE ar.id=?"),
    "agent_runtimes_model_name": "SELECT model_name FROM agent_runtimes WHERE id=?",
    "issue_status_by_repo_number": (
        "SELECT status FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1"),
    "issue_stage_by_repo_number": (
        "SELECT stage FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1"),
    "task_event_seq": "SELECT event_seq FROM agent_tasks WHERE id=? LIMIT 1",
    "patrol_a2a_unclaimed_rows": (
        "SELECT e.seq, e.repo_key, e.issue_id, e.agent_type, e.status, e.runtime, "
        "e.result, e.payload, e.created_at, e.started_at, e.completed_at "
        "FROM events e LEFT JOIN agent_tasks t ON t.event_seq = e.seq "
        "WHERE e.event_type='a2a_event' AND e.status='running' "
        "AND (e.runtime IS NULL OR e.runtime='') AND t.id IS NULL "
        "ORDER BY e.seq DESC"),
    "patrol_a2a_failed_dispatch_rows": (
        "SELECT seq, repo_key, issue_id, agent_type, status, runtime, result, "
        "payload, created_at, started_at, completed_at FROM events "
        "WHERE event_type='a2a_event' AND status='failed' AND ("
        + _A2A_FAILED_DISPATCH_LIKE_PRED + ") "
        "ORDER BY seq DESC"),
    "events_probe_unclaimed": (
        "SELECT e.seq FROM events e LEFT JOIN agent_tasks t ON t.event_seq = e.seq "
        "WHERE e.event_type='a2a_event' AND e.status='running' "
        "AND (e.runtime IS NULL OR e.runtime='') AND t.id IS NULL "
        "ORDER BY e.seq DESC LIMIT 1"),
    "events_probe_failed_dispatch": (
        "SELECT seq FROM events WHERE event_type='a2a_event' AND status='failed' "
        "AND (" + _A2A_FAILED_DISPATCH_LIKE_PRED + ") "
        "ORDER BY seq DESC LIMIT 1"),
    "tasks_probe_completed_cutoff": (
        "SELECT id FROM agent_tasks WHERE status='completed' AND completed_at > ? LIMIT 1"),
    "tasks_probe_completed_all": (
        "SELECT id FROM agent_tasks WHERE status='completed' AND id > ? "
        "ORDER BY id LIMIT 1"),
    "tasks_probe_running": "SELECT id FROM agent_tasks WHERE status='running' LIMIT 1",
    "tasks_probe_queued": "SELECT id FROM agent_tasks WHERE status='queued' LIMIT 1",
    "task_recheck_row": (
        "SELECT completed_at, agent_type, result_text FROM agent_tasks WHERE id=?"),
    "event_payload_status_a2a": (
        "SELECT payload, status FROM events WHERE repo_key=? AND issue_id=? "
        "AND event_type='a2a_event'"),
    "event_a2a_created_agent": (
        "SELECT created_at, agent_type FROM events WHERE repo_key=? AND issue_id=? "
        "AND event_type='a2a_event' AND COALESCE(status,'') != 'failed'"),
    "a2a_window_dedup_rows": (
        "SELECT seq, created_at, status, scene_id, idempotency_key, payload, "
        "result, summary FROM events "
        "WHERE repo_key=? AND issue_id=? AND event_type='a2a_event' "
        "AND agent_type=? ORDER BY seq DESC LIMIT 20"),
    "a2a_previous_event_row": (
        "SELECT seq, payload FROM events "
        "WHERE repo_key=? AND issue_id=? AND event_type='a2a_event' "
        "AND agent_type=? AND seq<? ORDER BY seq DESC LIMIT 1"),
    "a2a_storm_event_times": (
        "SELECT created_at FROM events WHERE repo_key=? AND issue_id=? "
        "AND event_type='a2a_event' AND agent_type=? ORDER BY seq DESC LIMIT 50"),
    "a2a_storm_skip_rows": (
        "SELECT created_at, detail FROM event_skipped WHERE repo_key=? "
        "AND issue_id=? AND event_type='a2a_event' ORDER BY id DESC LIMIT 100"),
    "task_created_at_by_agent": (
        "SELECT created_at FROM agent_tasks WHERE repo_key=? AND issue_id=? AND agent_type=?"),
    "tasks_running_rows": (
        "SELECT id, repo_key, issue_id, agent_type, runtime_id, started_at, created_at, "
        "stream_ended FROM agent_tasks WHERE status='running'"),
    "tasks_queued_rows": (
        "SELECT id, repo_key, issue_id, agent_type, runtime_id, created_at "
        "FROM agent_tasks WHERE status='queued'"),
    "runtime_health_bits": (
        "SELECT credential_id, status, last_seen_at, installed, healthy "
        "FROM agent_runtimes WHERE id=?"),
    "tasks_completed_page_cutoff": (
        "SELECT id, repo_key, issue_id, agent_type, completed_at FROM agent_tasks "
        "WHERE status='completed' AND completed_at > ? "
        "AND (completed_at > ? OR (completed_at = ? AND id > ?)) "
        "ORDER BY completed_at, id LIMIT ?"),
    "tasks_completed_page_all": (
        "SELECT id, repo_key, issue_id, agent_type, completed_at FROM agent_tasks "
        "WHERE status='completed' AND id > ? ORDER BY id LIMIT ?"),
    "runtime_instance_row": (
        "SELECT ar.name, rc.device_name, ar.credential_id "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE ar.id=?"),
    "engine_cap_flags": (
        "SELECT tag, priority, enabled FROM engine_capabilities "
        "WHERE runtime_id=? AND enabled=1 ORDER BY tag"),
    "engine_cap_tags_sorted": (
        "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 ORDER BY tag"),
    "engine_caps_by_runtime": (
        "SELECT id, tag, priority, enabled, created_at, updated_at FROM engine_capabilities "
        "WHERE runtime_id=? ORDER BY tag"),
    "runtime_utc_caliber_rows": "SELECT id, last_seen_at, updated_at FROM agent_runtimes",
    "runtime_set_timestamps": (
        "UPDATE agent_runtimes SET last_seen_at=?, updated_at=? WHERE id=?"),
    "health_task_rows_total": "SELECT COUNT(*) FROM agent_tasks",
    "health_task_status_counts": "SELECT status, COUNT(*) FROM agent_tasks GROUP BY status",
    "health_task_inflight_count": (
        "SELECT COUNT(*) FROM agent_tasks WHERE status IN ('dispatched','running')"),
    "health_runtime_rows": "SELECT status, last_seen_at, credential_id FROM agent_runtimes",
    "obs_sampler_task_queued": (
        "SELECT COALESCE(agent_type,'unknown'), COUNT(*) FROM agent_tasks "
        "WHERE status='queued' GROUP BY agent_type"),
    "obs_sampler_task_running": (
        "SELECT COALESCE(agent_type,'unknown'), COUNT(*) FROM agent_tasks "
        "WHERE status IN ('dispatched','running') GROUP BY agent_type"),
    "obs_sampler_task_stuck_candidates": (
        "SELECT COALESCE(t.agent_type,'unknown'), t.id, t.started_at "
        "FROM agent_tasks t "
        "WHERE t.status='running' AND t.started_at IS NOT NULL AND t.started_at != ''"),
    "obs_sampler_task_stuck_messages": (
        "SELECT m.task_id, m.created_at FROM task_messages m "
        "JOIN agent_tasks t ON t.id = m.task_id "
        "WHERE t.status='running'"),
    "alerts_task_queued_counts": (
        "SELECT repo_key, COUNT(*) FROM agent_tasks "
        "WHERE repo_key IS NOT NULL AND repo_key != '' AND status='queued' GROUP BY repo_key"),
    "alerts_task_stuck_candidates": (
        "SELECT t.repo_key, t.id, t.started_at FROM agent_tasks t "
        "WHERE t.repo_key IS NOT NULL AND t.repo_key != '' "
        "AND t.status='running' AND t.started_at IS NOT NULL AND t.started_at != ''"),
    "alerts_task_stuck_messages": (
        "SELECT m.task_id, m.created_at FROM task_messages m "
        "JOIN agent_tasks t ON t.id = m.task_id "
        "WHERE t.repo_key IS NOT NULL AND t.repo_key != '' AND t.status='running'"),
    "skill_row_by_id": (
        "SELECT id, skill_name, display_name, description, agent_type, skill_path, file_path, "
        "scope, owner_id, content_hash FROM skill WHERE id=? AND is_active=1"),
    "skill_by_name_scope": (
        "SELECT id, content_hash, file_path FROM skill WHERE skill_name=? AND scope=? LIMIT 1"),
    "skill_hash_by_key": (
        "SELECT id, content_hash, file_path, is_active FROM skill "
        "WHERE skill_name=? AND scope=? AND owner_id=? LIMIT 1"),
    "skill_hash_by_id": "SELECT id, content_hash, file_path, is_active FROM skill WHERE id=?",
    "skill_hashes_by_name_scope": (
        "SELECT owner_id, content_hash FROM skill WHERE skill_name=? AND scope=? AND is_active=1"),
    "skill_id_user_owner": (
        "SELECT id FROM skill WHERE skill_name=? AND scope='user' AND owner_id=? AND is_active=1 "
        "LIMIT 1"),
    "skill_id_repo_owner": (
        "SELECT id FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? AND is_active=1 "
        "LIMIT 1"),
    "skill_id_official": (
        "SELECT id FROM skill WHERE skill_name=? AND scope='official' AND is_active=1 LIMIT 1"),
    "skill_id_by_owner_scope": (
        "SELECT id, display_name FROM skill WHERE skill_name=? AND scope=? AND owner_id=? LIMIT 1"),
    "skill_display_names_by_scope": (
        "SELECT id, display_name FROM skill WHERE scope=? AND owner_id=? AND is_active=1"),
    "skill_display_names_by_official_scope": (
        "SELECT id, display_name FROM skill WHERE scope='official' AND is_active=1"),
    "skill_scope_repo_owner": (
        "SELECT id, owner_id FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? "
        "AND is_active=1 LIMIT 1"),
    "skill_scope_official": (
        "SELECT id FROM skill WHERE skill_name=? AND scope='official' AND is_active=1 LIMIT 1"),
    "skill_scope_user_any": (
        "SELECT id, owner_id FROM skill WHERE skill_name=? AND scope='user' AND is_active=1 "
        "LIMIT 1"),
    "skills_official_by_agent": (
        "SELECT id, skill_name, display_name, description, agent_type, skill_path, file_path, "
        "scope, owner_id, content_hash FROM skill "
        "WHERE agent_type=? AND is_active=1 AND scope='official' ORDER BY id"),
    "skills_user_by_owner": (
        "SELECT id, skill_name, agent_type, description, scope, owner_id, file_path, category_id "
        "FROM skill WHERE scope='user' AND owner_id=? ORDER BY id"),
    "skill_like_count": "SELECT like_count FROM skill WHERE id=?",
    "skill_repo_owner_prefix": (
        "UPDATE skill SET owner_id='gitcode:'||owner_id "
        "WHERE scope='repo' AND owner_id!='' AND owner_id NOT LIKE '%:%'"),
    "skill_obs_update": (
        "UPDATE skill SET file_path=?, display_name=?, agent_type=?, description=?, "
        "category_id=?, updated_by=?, is_active=1, content_hash=?, updated_at=datetime('now') "
        "WHERE id=?"),
    "skill_obs_insert": (
        "INSERT INTO skill (skill_name, display_name, description, agent_type, file_path, "
        "scope, owner_id, created_by, updated_by, is_active, category_id, content_hash) "
        "VALUES (?,?,?,?,?,?,?,?,?,1,?,?)"),
    "skill_category_tags_update": (
        "UPDATE skill SET cat_l1_id=?, cat_l2_id=?, tags=?, updated_at=datetime('now') "
        "WHERE id=?"),
    "skill_scope_move_update": (
        "UPDATE skill SET scope=?, owner_id=?, file_path=?, updated_by=?, "
        "updated_at=datetime('now') WHERE id=?"),
    "skill_content_hash_update": (
        "UPDATE skill SET content_hash=?, updated_at=datetime('now') WHERE id=?"),
    "skill_row_create_ignore": (
        "INSERT OR IGNORE INTO skill (skill_name, display_name, description, agent_type, "
        "skill_path, scope, owner_id, created_by, updated_by) VALUES (?,?,?,?,?,?,?,?,?)"),
    "skill_like_inc": "UPDATE skill SET like_count=like_count+1 WHERE id=?",
    "skill_like_dec": "UPDATE skill SET like_count=like_count-1 WHERE id=?",
    "skill_detail_extra_by_id": (
        "SELECT summary, download_count, created_at, updated_at, created_by, updated_by "
        "FROM skill WHERE id=?"),
    "skill_summary_update": "UPDATE skill SET summary=?, updated_at=datetime('now') WHERE id=?",
    "skill_overview_update": (
        "UPDATE skill SET description=?, summary=?, cat_l1_id=?, cat_l2_id=?, tags=?, "
        "intro_override=?, custom_vars=?, updated_at=datetime('now') WHERE id=?"),
    "skill_meta_patch_update": (
        "UPDATE skill SET description=?, agent_type=?, category_id=?, cat_l1_id=?, "
        "cat_l2_id=?, tags=?, summary=?, display_name=?, updated_by=?, "
        "updated_at=datetime('now') WHERE id=?"),
    "skill_download_inc": (
        "UPDATE skill SET download_count=COALESCE(download_count,0)+1 WHERE id=?"),
    "skill_intro_override_update": (
        "UPDATE skill SET intro_override=?, updated_at=datetime('now') WHERE id=?"),
    "skill_custom_vars_update": (
        "UPDATE skill SET custom_vars=?, updated_at=datetime('now') WHERE id=?"),
    "skill_custom_vars_by_id": "SELECT custom_vars FROM skill WHERE id=?",
    "skill_intro_override_by_id": (
        "SELECT intro_override FROM skill WHERE id=?"),
    "skill_version_latest": (
        "SELECT version, uploaded_at, uploaded_by, change_note FROM grape_t_skill_version "
        "WHERE skill_id=? ORDER BY uploaded_at DESC, id DESC LIMIT 1"),
    "skill_versions_by_skill": (
        "SELECT version, uploaded_at, uploaded_by, change_note FROM grape_t_skill_version "
        "WHERE skill_id=? ORDER BY uploaded_at DESC, id DESC"),
    "skill_version_insert": (
        "INSERT INTO grape_t_skill_version (id, skill_id, version, change_note, uploaded_at, uploaded_by) "
        "VALUES (?,?,?,?,?,?)"),
    "skill_file_delete_by_skill": "DELETE FROM grape_t_skill_file WHERE skill_id=?",
    "skill_file_insert": (
        "INSERT INTO grape_t_skill_file (id, skill_id, path, size) VALUES (?,?,?,?)"),
    "skill_files_by_skill": (
        "SELECT path, size FROM grape_t_skill_file WHERE skill_id=? ORDER BY path"),
    "skill_file_count": "SELECT COUNT(*) FROM grape_t_skill_file WHERE skill_id=?",
    "skill_comment_count": "SELECT COUNT(*) FROM grape_t_skill_comment WHERE skill_id=?",
    "skill_comments_page": (
        "SELECT id, user_id, user_name, content, created_at FROM grape_t_skill_comment "
        "WHERE skill_id=? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"),
    "skill_comment_insert": (
        "INSERT INTO grape_t_skill_comment (id, skill_id, user_id, user_name, content, created_at) "
        "VALUES (?,?,?,?,?,?)"),
    "skills_related_pool": (
        "SELECT id, skill_name, display_name, description, agent_type, scope, owner_id, tags, "
        "like_count, category_id, summary FROM skill "
        "WHERE is_active=1 AND id<>? ORDER BY like_count DESC, id DESC LIMIT "
        + str(_SKILL_RELATED_POOL_SIZE) + ""),
    "runtimes_all": (
        f"SELECT {', '.join(_RUNTIME_COLS)} FROM agent_runtimes ORDER BY name"),
    "runtimes_by_scope": (
        f"SELECT {', '.join(_RUNTIME_COLS)} FROM agent_runtimes "
        "WHERE scope=? AND (owner_id=? OR owner_id='') ORDER BY name"),
    "runtime_id_local_direct": (
        "SELECT id FROM agent_runtimes WHERE lower(name)=? AND credential_id=0 AND installed=1 "
        "ORDER BY id LIMIT 1"),
    "runtime_id_by_name_scope_owner": (
        "SELECT ar.id FROM agent_runtimes ar "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE lower(ar.name)=? AND ar.scope=? AND ar.owner_id=? "
        "AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') "
        "ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1"),
    "runtime_id_by_name_scope_shared": (
        "SELECT ar.id FROM agent_runtimes ar "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE lower(ar.name)=? AND ar.scope=? AND ar.owner_id='' "
        "AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') "
        "ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1"),
    "runtime_id_by_name_scope_owner_excl_local": (
        "SELECT ar.id FROM agent_runtimes ar "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE lower(ar.name)=? AND ar.scope=? AND ar.owner_id=? "
        "AND ar.credential_id<>0 "
        "AND (rc.status IS NULL OR rc.status='active') "
        "ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1"),
    "runtime_age": "SELECT MIN(updated_at) FROM agent_runtimes",
    "skill_update_content_hash": "UPDATE skill SET content_hash=?, file_path=? WHERE id=?",
    "skill_update_content_hash_only": "UPDATE skill SET content_hash=? WHERE id=?",
    "skill_delete_by_owner_scope": (
        "DELETE FROM skill WHERE skill_name=? AND scope=? AND owner_id=?"),
    "runtime_insert_default": (
        "INSERT INTO agent_runtimes (name, display_name, installed, cli_path, version, healthy, "
        "pip_package, scope, owner_id) VALUES (?,?,?,?,?,?,?,?,'')"),
    "meta_upsert": "INSERT INTO meta (`key`, value) VALUES (?, ?) "
                   "ON CONFLICT(`key`) DO UPDATE SET value=excluded.value",
    "meta_upsert_update": "UPDATE meta SET value=? WHERE key=?",
    "meta_upsert_insert": "INSERT INTO meta (key, value) VALUES (?, ?)",
    "meta_insert_absent": "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
    "runtime_locality": (
        "SELECT ar.credential_id, rc.last_ip FROM agent_runtimes ar "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id WHERE ar.id=?"),
    "runtime_engine_name": "SELECT name FROM agent_runtimes WHERE id=?",
    "trace_tasks_unstamped": (
        "SELECT id, repo_key, issue_id FROM agent_tasks "
        "WHERE trace_id IS NULL OR trace_id='' LIMIT ?"),
    "trace_task_stamp": "UPDATE agent_tasks SET trace_id=?, pipeline_trace_id=? WHERE id=?",
    "task_context_version_set": "UPDATE agent_tasks SET context_version=? WHERE id=? AND context_version IS NULL",
    "task_context_version_get": "SELECT context_version FROM agent_tasks WHERE id=?",
    "trace_task_trace_ids": "SELECT trace_id, pipeline_trace_id FROM agent_tasks WHERE id=?",
    "trace_task_messages": (
        "SELECT seq, type, tool, content, input_json, output, created_at "
        "FROM task_messages WHERE task_id=? ORDER BY seq LIMIT ?"),
    "trace_task_messages_all": (
        "SELECT seq, type, tool, content, input_json, output, created_at "
        "FROM task_messages WHERE task_id=? ORDER BY seq"),
    "trace_task_messages_after": (
        "SELECT seq, type, tool, content, input_json, output, created_at "
        "FROM task_messages WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?"),
    "trace_task_messages_after_all": (
        "SELECT seq, type, tool, content, input_json, output, created_at "
        "FROM task_messages WHERE task_id=? AND seq>? ORDER BY seq"),
    "trace_runtime_label": (
        "SELECT COALESCE(NULLIF(r.name,''), NULLIF(r.provider,''), ''), "
        "COALESCE(rc.device_name, rc.name, '') FROM agent_runtimes r "
        "LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id WHERE r.id=?"),
    "lock_insert": (
        "INSERT INTO distributed_locks (lock_key, holder, locked_at, expires_at, "
        "update_at, created_at) VALUES (?, ?, ?, ?, ?, ?)"),
    "lock_row": "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?",
    "lock_takeover": (
        "UPDATE distributed_locks SET holder=?, locked_at=?, expires_at=?, update_at=? "
        "WHERE lock_key=? AND expires_at < ?"),
    "lock_holder": "SELECT holder FROM distributed_locks WHERE lock_key=?",
    "lock_release": "DELETE FROM distributed_locks WHERE lock_key=? AND holder=?",
    "lock_renew": (
        "UPDATE distributed_locks SET expires_at=?, update_at=? "
        "WHERE lock_key=? AND holder=?"),
    "lock_cleanup": "DELETE FROM distributed_locks WHERE expires_at < ? AND holder != ?",
    "autopilot_executions_delete_by_task": "DELETE FROM autopilot_executions WHERE task_id=?",
    "autopilot_findings_set": "UPDATE autopilot_executions SET findings_json=? WHERE id=?",
    "autopilot_execution_findings_result": (
        "SELECT findings_json, result FROM autopilot_executions WHERE id=?"),
    "autopilot_execution_detail": (
        "SELECT task_id, findings_json, result, status FROM autopilot_executions WHERE id=?"),
    "skill_display_name_official": (
        "SELECT display_name FROM skill WHERE skill_name=? AND is_active=1 AND scope='official'"),
    "credential_health_rows": (
        "SELECT name, status, last_seen_at FROM runtime_credentials WHERE status != 'revoked'"),
    "credential_id_by_name": "SELECT id FROM runtime_credentials WHERE name=?",
    "credential_id_by_name_owned": (
        "SELECT id FROM runtime_credentials WHERE name=? AND owner_name=? AND scope=?"),
    "runtime_credential_owner_scope_by_id": (
        "SELECT owner_name, scope FROM runtime_credentials WHERE id=?"),
    "rollup_task_counts_by_created": (
        "SELECT repo_key, status, COUNT(*) FROM agent_tasks"
        " WHERE created_at >= ? AND created_at < ?"
        " AND repo_key IS NOT NULL AND repo_key != ''"
        " GROUP BY repo_key, status"),
    "rollup_task_counts_by_completed": (
        "SELECT repo_key, status, COUNT(*) FROM agent_tasks"
        " WHERE completed_at >= ? AND completed_at < ?"
        " AND repo_key IS NOT NULL AND repo_key != ''"
        " GROUP BY repo_key, status"),
    "rollup_task_timeout_counts": (
        "SELECT repo_key, COUNT(*) FROM agent_tasks"
        " WHERE completed_at >= ? AND completed_at < ?"
        "   AND status='failed'"
        "   AND (result_text LIKE ? OR errors LIKE ?)"
        "   AND repo_key IS NOT NULL AND repo_key != ''"
        " GROUP BY repo_key"),
    "rollup_task_timing_rows": (
        "SELECT repo_key, created_at, started_at, completed_at FROM agent_tasks"
        " WHERE started_at >= ? AND started_at < ?"
        " AND repo_key IS NOT NULL AND repo_key != ''"),
    "rollup_event_cascade_counts": (
        "SELECT repo_key, COUNT(*) FROM events"
        " WHERE completed_at >= ? AND completed_at < ?"
        "   AND report_missing=1"
        "   AND repo_key IS NOT NULL AND repo_key != ''"
        " GROUP BY repo_key"),
    "rollup_online_credentials": (
        "SELECT COUNT(*) FROM runtime_credentials"
        " WHERE status != 'revoked' AND last_seen_at IS NOT NULL"
        " AND last_seen_at >= ?"),
    "issue_bound_scene_rows": (
        "SELECT id, repo_key, issue_number, scene_id FROM issue WHERE scene_id != ''"),
    "issue_scene_set_cas": "UPDATE issue SET scene_id=? WHERE id=? AND scene_id=?",
    "issue_vcs_index_rows": (
        "SELECT id, issue_number, vcs_exists, vcs_checked_at FROM issue WHERE repo_key=?"),
    "repo_issue_pool_rows": (
        "SELECT issue_number, created_at, status, scene_id FROM issue WHERE repo_key=?"),
    "issue_vcs_backfill_repos": (
        "SELECT DISTINCT repo_key FROM issue "
        "WHERE vcs_checked_at IS NULL OR vcs_checked_at=''"),
    "issue_vcs_checked_count": (
        "SELECT COUNT(*) FROM issue WHERE repo_key=? AND vcs_checked_at IS NOT NULL"),
    "runtime_credentials_gap_rows": (
        "SELECT id, device_name, name, last_seen_at, repo_key, org_id, scope, device_state"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    "runtime_credentials_silent_rows": (
        "SELECT id, name, device_name, scope, owner_name, org_id, last_seen_at,"
        " status, repo_key FROM runtime_credentials WHERE status != 'revoked'"),
    "runtime_credentials_acp_state_rows": (
        "SELECT device_name, name, acp_state_db_bytes, acp_state_db_cleanup_counts,"
        " acp_state_db_bytes_freed_total, acp_resume_skipped_total"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    # ── 节点 /tmp 水位与 janitor 清理量（insight/observability/tmp_usage.py；Issue #4445）──
    # worker 最小依赖不含 prometheus_client，远端 agent 进程也没有 /metrics 端点 —— 心跳
    # 落库是唯一通路；控制面 scrape 时按 host 采样并转成 grape_node_tmp_* 序列（同 #3773）。
    # `tmp_percent` 是百分数（0~100），比率换算在 insight 侧做，本域只给原始列。
    # QA 第二轮 Optional：多带 `last_seen_at` 供 insight 侧做时效判定——worker 下线/
    # 失联后该行仍是 `status='active'`，若只按 host 暴露最后值，一台曾经 92% 的节点会
    # 永久触发 GrapeWorkerTmpUsageCritical（`for: 5m` 对静态值无效）。列序保持前 6 列
    # 不变（调用方按下标解包），新增会话临时根列追加在末尾。
    "runtime_credentials_tmp_rows": (
        "SELECT device_name, name, tmp_percent, tmp_janitor_removed_items_total,"
        " tmp_janitor_removed_bytes_total, last_seen_at,"
        " session_tmpdir_space_fallback_total, session_tmpdir_high_usage_total,"
        " session_tmpdir_unavailable_total"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    "runtime_credentials_codearts_tasks_rows": (
        "SELECT device_name, name, codearts_tasks_residual_dirs,"
        " codearts_tasks_residual_bytes, last_seen_at"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    "runtime_credentials_proc_orphan_rows": (
        "SELECT device_name, name, proc_orphan_removed_total, proc_orphan_kept_total,"
        " proc_orphan_escalated_total, proc_orphan_failed_total, last_seen_at"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    "runtime_credentials_vcs_legacy_auth_rows": (
        "SELECT device_name, name, vcs_legacy_auth_failures_401,"
        " vcs_legacy_auth_failures_403, last_seen_at"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    "agent_task_activity_rows": (
        "SELECT repo_key, created_at, started_at, completed_at FROM agent_tasks"
        " WHERE repo_key IS NOT NULL AND repo_key != ''"),
    # ── 全局搜索（insight/routes/search.py 跨域收口）────────────────────────
    # events / agent_type 归本域；具名查询承载跨域读，调用方不持有 SQL。
    # Issue #7793：events 按 title/event_type/repo_key 列过滤走 FTS5 trigram
    # （grape_t_events_search_fts）或 MySQL FULLTEXT；短关键词与全文索引不适用时回退 LIKE。
    # 两条都**不按仓库过滤**、也不过滤 `enable`：库层 LIMIT 先于调用方
    # Python 侧的「可见仓库」过滤生效，权限判定仍留调用方。
    "events_search_global": (
        "SELECT seq, repo_key, event_type, title, status FROM events"
        " WHERE seq IN (SELECT rowid FROM grape_t_events_search_fts"
        " WHERE grape_t_events_search_fts MATCH ?)"
        " ORDER BY seq DESC LIMIT ?"),
    "events_search_global_like": (
        "SELECT seq, repo_key, event_type, title, status FROM events"
        " WHERE LOWER(title) LIKE ? OR LOWER(event_type) LIKE ? OR LOWER(repo_key) LIKE ?"
        " ORDER BY seq DESC LIMIT ?"),
    "agent_type_search_global": (
        "SELECT agent_type, display_name, icon FROM agent_type"
        " WHERE LOWER(agent_type) LIKE ? OR LOWER(display_name) LIKE ? LIMIT ?"),
    "runtime_credentials_619821": (
        "SELECT rc.id, rc.device_name, rc.cpu_percent, rc.memory_percent, rc.disk_percent,"
        " rc.bandwidth_percent, COALESCE(hs.health_score, 0), rc.status, rc.last_seen_at"
        " FROM runtime_credentials rc"
        " LEFT JOIN runtime_health_scores hs ON hs.runtime_id = rc.id"
        " WHERE rc.status != 'revoked'"),
    "qa_gate_latest_event_by_scene_full": (
        "SELECT seq, status, result, summary, structured_output, exit_code, duration,"
        " failure_info, payload FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND scene_id=? ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_by_scene_mid": (
        "SELECT seq, status, result, summary, structured_output, exit_code, duration"
        " FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND scene_id=? ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_by_scene": (
        "SELECT seq, status, result, summary, structured_output FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND scene_id=? ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_by_scene_text": (
        "SELECT seq, status, result, summary FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND scene_id=? ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_default_scene_full": (
        "SELECT seq, status, result, summary, structured_output, exit_code, duration,"
        " failure_info, payload FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND (scene_id=? OR scene_id='' OR scene_id IS NULL) "
        "ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_default_scene_mid": (
        "SELECT seq, status, result, summary, structured_output, exit_code, duration"
        " FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND (scene_id=? OR scene_id='' OR scene_id IS NULL) "
        "ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_default_scene": (
        "SELECT seq, status, result, summary, structured_output FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND (scene_id=? OR scene_id='' OR scene_id IS NULL) "
        "ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_default_scene_text": (
        "SELECT seq, status, result, summary FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND (scene_id=? OR scene_id='' OR scene_id IS NULL) "
        "ORDER BY seq DESC LIMIT 1"),
    "qa_gate_event_created_at": (
        "SELECT created_at FROM events WHERE seq=? LIMIT 1"),
    "qa_gate_latest_pr_payload": (
        "SELECT payload FROM events WHERE repo_key=? AND issue_id IN (?, ?) "
        "AND event_type IN ('note_hook_pr','pull_request_opened',"
        "'pull_request_updated','pull_request_merged') "
        "ORDER BY seq DESC LIMIT 1"),
    "takeover_session_status_by_task": (
        "SELECT status FROM takeover_sessions WHERE task_id=? "
        "ORDER BY created_at DESC LIMIT 1"),
    "takeover_finish_requested_by_task": (
        "SELECT finish_requested_at FROM takeover_sessions WHERE task_id=? "
        "ORDER BY created_at DESC LIMIT 1"),
    "takeover_touch_updated_at": (
        "UPDATE takeover_sessions SET updated_at=? WHERE id=?"),
    "issue_unattributed_by_login": (
        "SELECT id FROM issue "
        "WHERE repo_key=? AND (user_id IS NULL OR user_id='' OR user_id='0') "
        "AND (LOWER(assignee)=LOWER(?) OR LOWER(created_by)=LOWER(?)) "
        "ORDER BY id LIMIT ?"),
}

# Issue #7793：MySQL 侧搜索语句（FULLTEXT 索引与 SQLite FTS5 表不同，按后端切换）。
_ANY_QUERIES_MYSQL = {
    "events_search_global": (
        "SELECT seq, repo_key, event_type, title, status FROM events"
        " WHERE MATCH(title, event_type, repo_key) AGAINST (? IN BOOLEAN MODE)"
        " AND (LOWER(title) LIKE ? OR LOWER(event_type) LIKE ? OR LOWER(repo_key) LIKE ?)"
        " ORDER BY seq DESC LIMIT ?"),
    "events_search_global_like": (
        "SELECT seq, repo_key, event_type, title, status FROM events"
        " WHERE LOWER(title) LIKE ? OR LOWER(event_type) LIKE ? OR LOWER(repo_key) LIKE ?"
        " ORDER BY seq DESC LIMIT ?"),
    "agent_type_search_global": (
        "SELECT agent_type, display_name, icon FROM agent_type"
        " WHERE LOWER(agent_type) LIKE ? OR LOWER(display_name) LIKE ? LIMIT ?"),
}


@contextmanager
def _any_cursor(write: bool = False, hold_process_lock: bool = True):
    """runtime 基表游标：统一走内核唯一路由判定（`db_registry.cursor_for("runtime")`）。

    Issue #4375：原实现自带第二套判定（`uses_own_dsn("runtime") ? 域连接 : 进程主库`）。
    现在统一听 `db_registry.route_of`：自有 DSN 或本域进程 → 域连接；`lib_enabled` 且
    缺 DSN 的三库拓扑 → 显式 `DomainUnavailable`，绝不回落。

    写/默认读路径：未持锁时走 `read_cursor_for`，已持进程 `db_lock` 时仍走带锁游标
    （read-your-write 不得丢失）；写路径恒走带锁 `cursor_for(write=True)`。
    `hold_process_lock=False`（仅限只读）走 `cursor_for(..., hold_process_lock=False)`，
    供 `/metrics` 采样链等「不得持进程锁读热表」的调用方使用。
    """
    if write:
        with db_registry.cursor_for("runtime", write=True) as c:
            with guard_search_cursor(c):
                yield c
        return
    if not hold_process_lock:
        with db_registry.cursor_for("runtime", hold_process_lock=False) as c:
            yield c
        return
    if db_registry.db_lock_held():
        with db_registry.cursor_for("runtime") as c:
            with guard_search_cursor(c):
                yield c
        return
    with db_registry.read_cursor_for("runtime") as c:
        with guard_search_cursor(c):
            yield c


@contextmanager
def _owner_cursor(cursor: Any = None):
    if cursor is not None and not db_registry.uses_own_dsn("runtime"):
        yield cursor
        return
    with _any_cursor() as c:
        yield c


_MYSQL_INDEX_HINTS = {
    "tasks_completed_page_cutoff": "idx_tasks_status_completed_id",
    "tasks_probe_completed_cutoff": "idx_tasks_status_completed_id",
}


def _any_sql(name: str) -> str:
    sql = _ANY_QUERIES.get(name)
    _mysql = mysql_backend()
    if _mysql and name in _ANY_QUERIES_MYSQL:
        sql = _ANY_QUERIES_MYSQL[name]
    if sql is None:
        raise KeyError(f"unknown portable query: {name}")
    hint = _MYSQL_INDEX_HINTS.get(name)
    if hint and _mysql:
        sql = sql.replace("FROM agent_tasks ",
                          f"FROM agent_tasks FORCE INDEX ({hint}) ", 1)
    return sql


def read_one_any(name: str, params: tuple = ()) -> Any | None:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return c.fetchone()


def read_all_any(name: str, params: tuple = ()) -> list[Any]:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return list(c.fetchall() or [])


_BATCH_IN_CHUNK = 200


def _coerce_int_id(val) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _chunk_ids(ids) -> list[list[int]]:
    vals = []
    for i in ids or ():
        v = _coerce_int_id(i)
        if v:
            vals.append(v)
    return [vals[i:i + _BATCH_IN_CHUNK] for i in range(0, len(vals), _BATCH_IN_CHUNK)]


def runtimes_by_credentials_full(credential_ids) -> dict[int, list[tuple]]:
    """批量按凭据读引擎行（一次/分块 IN 查询），返回 {credential_id: rows}。"""
    chunks = _chunk_ids(credential_ids)
    if not chunks:
        return {}
    out: dict[int, list[tuple]] = {}
    with _any_cursor() as c:
        for chunk in chunks:
            marks = ",".join("?" * len(chunk))
            c.execute(
                "SELECT credential_id, id, name, version, healthy, installed, status, "
                "last_seen_at, local_skills, skill_scan_result, worker_version, scene_tags, alias "
                f"FROM agent_runtimes WHERE credential_id IN ({marks})",
                tuple(chunk))
            for r in c.fetchall() or []:
                out.setdefault(int(r[0]), []).append(tuple(r[1:]))
    return out


def engine_cap_flags_batch(runtime_ids) -> dict[int, list[tuple]]:
    """批量读引擎启用标签（tag/priority/enabled），返回 {runtime_id: rows}。"""
    chunks = _chunk_ids(runtime_ids)
    if not chunks:
        return {}
    out: dict[int, list[tuple]] = {}
    with _any_cursor() as c:
        for chunk in chunks:
            marks = ",".join("?" * len(chunk))
            c.execute(
                "SELECT runtime_id, tag, priority, enabled FROM engine_capabilities "
                f"WHERE runtime_id IN ({marks}) AND enabled=1 ORDER BY runtime_id, tag",
                tuple(chunk))
            for r in c.fetchall() or []:
                out.setdefault(int(r[0]), []).append((r[1], r[2], r[3]))
    return out


def engine_cap_tags_sorted_batch(runtime_ids) -> dict[int, list[str]]:
    """批量读引擎启用标签名（按 tag 排序），返回 {runtime_id: [tag, ...]}。"""
    chunks = _chunk_ids(runtime_ids)
    if not chunks:
        return {}
    out: dict[int, list[str]] = {}
    with _any_cursor() as c:
        for chunk in chunks:
            marks = ",".join("?" * len(chunk))
            c.execute(
                "SELECT runtime_id, tag FROM engine_capabilities "
                f"WHERE runtime_id IN ({marks}) AND enabled=1 ORDER BY runtime_id, tag",
                tuple(chunk))
            for r in c.fetchall() or []:
                out.setdefault(int(r[0]), []).append(r[1])
    return out

def named_query_sql(name: str) -> str:
    return _any_sql(name)


def template_engine_credentials_by_ids(credential_ids: list) -> list[tuple]:
    ids = sorted({int(x) for x in (credential_ids or []) if x})
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    with _any_cursor() as c:
        c.execute(
            "SELECT id, name, device_name, status, cred_type, COALESCE(scope,''), "
            "COALESCE(owner_name,''), COALESCE(owner_id,''), COALESCE(repo_key,'') "
            f"FROM runtime_credentials WHERE id IN ({ph})",
            tuple(ids))
        return list(c.fetchall() or [])


def template_engine_runtimes_by_credentials(credential_ids: list,
                                            engine_names: list | None = None) -> list[tuple]:
    ids = sorted({int(x) for x in (credential_ids or []) if x})
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    where = [f"credential_id IN ({ph})"]
    params: list = list(ids)
    if engine_names is not None:
        from src.domains.runtime.engine.descriptor import get_registry
        from src.domains.runtime.engine.instances import normalize_engine_name
        _reg = get_registry()
        _tokens: set = set()
        _prefixes: set = set()
        for _name in engine_names:
            _raw = str(_name or "").strip().lower()
            if not _raw:
                continue
            _tokens.add(_raw)
            _norm = str(normalize_engine_name(_raw) or _raw).strip().lower()
            _tokens.add(_norm)
            _canon = _reg.resolve(_norm.split(":", 1)[0]) or _norm.split(":", 1)[0]
            if _canon:
                _tokens.add(_canon)
                _prefixes.add(_canon)
                for _alias in (_reg.get(_canon) or {}).get("aliases") or []:
                    _ak = str(_alias or "").strip().lower()
                    if _ak:
                        _tokens.add(_ak)
                        _prefixes.add(_ak)
        if not _tokens:
            return []
        _toks = sorted(_tokens)
        _pfxs = sorted(_prefixes)
        _clauses = ["LOWER(name) IN (" + ",".join("?" * len(_toks)) + ")"]
        _clauses.extend(["LOWER(name) LIKE ?"] * len(_pfxs))
        where.append("(" + " OR ".join(_clauses) + ")")
        params.extend(_toks)
        params.extend(f"{p}:%" for p in _pfxs)
    with _any_cursor() as c:
        c.execute(
            "SELECT id, name, credential_id, status, healthy, installed, last_seen_at, "
            "detached_from_scenes_at FROM agent_runtimes WHERE " + " AND ".join(where),
            tuple(params))
        return list(c.fetchall() or [])


def explain_named_query(name: str, params: tuple = ()) -> list[tuple]:
    sql = _any_sql(name)
    from src.kernel.session_manager import _is_mysql_backend
    verb = "EXPLAIN" if _is_mysql_backend() else "EXPLAIN QUERY PLAN"
    with _any_cursor() as c:
        c.execute(f"{verb} {sql}", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def patrol_dispatch_stall_threshold_seconds() -> int:
    from src.domains.runtime.engine.service import _STALE_QUEUED_THRESHOLD
    return int(_STALE_QUEUED_THRESHOLD)


def exec_any(name: str, params: tuple = ()) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(_any_sql(name), params)
        return int(getattr(cur, "rowcount", 0) or 0)



def qa_gate_latest_event_any(repo_key: str, issue_tags, scene_id: str,
                            default_scene: bool = False) -> tuple[Any, ...] | None:
    _base = ("qa_gate_latest_event_default_scene" if default_scene
             else "qa_gate_latest_event_by_scene")
    _params = (repo_key, issue_tags[0], issue_tags[1], scene_id)
    for _name in (_base + "_full", _base + "_mid", _base):
        try:
            _row = read_one_any(_name, _params)
            return tuple(_row) if _row is not None else None
        except Exception as _e:
            log.debug(f"qa gate: query {_name} unavailable, fallback: {_e}")
    _row = read_one_any(_base + "_text", _params)
    return tuple(_row) if _row is not None else None


def qa_gate_latest_pr_payload_any(repo_key: str, issue_tags) -> Any | None:
    _row = read_one_any("qa_gate_latest_pr_payload",
                        (repo_key, issue_tags[0], issue_tags[1]))
    return _row[0] if _row else None



def takeover_finish_requested_any(task_id: str) -> bool:
    _task = "" if task_id is None else str(task_id)
    _row = read_one_any("takeover_finish_requested_by_task", (_task,))
    return bool(_row and int(_row[0] or 0) > 0)


def takeover_session_status_any(task_id: str) -> str | None:
    _task = "" if task_id is None else str(task_id)
    _row = read_one_any("takeover_session_status_by_task", (_task,))
    return _row[0] if _row else None



def takeover_touch_updated_at_any(session_id: str, updated_at: str) -> int:
    _sid = "" if session_id is None else str(session_id)
    _ts = "" if updated_at is None else str(updated_at)
    with _any_cursor(write=True) as c:
        cur = c.execute(_any_sql("takeover_touch_updated_at"), (_ts, _sid))
        return int(getattr(cur, "rowcount", 0) or 0)



def runtime_credentials_gap_rows_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("runtime_credentials_gap_rows")]


def runtime_credentials_silent_rows_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("runtime_credentials_silent_rows")]


def mark_silent_devices(offline_pending_sec: float = 24 * 3600,
                        retired_sec: float = 7 * 24 * 3600,
                        now: str = "") -> dict[str, int]:
    from datetime import datetime, timezone

    now_dt = datetime.now(timezone.utc)
    if now:
        try:
            parsed = datetime.fromisoformat(str(now).strip().replace("Z", "+00:00"))
            now_dt = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except Exception:
            log.warning(f"mark_silent_devices: 非法 now={now!r}，回退当前时间")
    now_iso = now_dt.isoformat()
    out = {"checked": 0, "offline_pending": 0, "retired": 0}
    with _any_cursor(write=True) as c:
        c.execute(_any_sql("runtime_credential_lifecycle_rows"))
        rows = list(c.fetchall() or [])
        for rid, last_seen, state in rows:
            out["checked"] += 1
            raw = str(last_seen or "").strip().replace("Z", "+00:00")
            if not raw:
                continue
            try:
                ls = datetime.fromisoformat(raw)
            except Exception:
                log.warning(f"mark_silent_devices: 设备 {rid} 非法 last_seen_at={last_seen!r}，跳过")
                continue
            if not ls.tzinfo:
                ls = ls.replace(tzinfo=timezone.utc)
            silent = (now_dt - ls).total_seconds()
            cur = str(state or "active")
            target = ""
            if silent > float(retired_sec) and cur in ("active", "offline_pending"):
                target = "retired"
            elif silent > float(offline_pending_sec) and cur == "active":
                target = "offline_pending"
            if not target:
                continue
            c.execute(_any_sql("runtime_credential_set_device_state"),
                      (target, now_iso, rid, cur, last_seen))
            if int(getattr(c, "rowcount", 0) or 0):
                out[target] += 1
    return out


def agent_task_activity_rows_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("agent_task_activity_rows")]



def agent_runtime_health_snapshot_any() -> tuple[Any | None, int]:
    with _any_cursor() as c:
        c.execute(_any_sql("agent_runtimes_34b97d"))
        ready_row = c.fetchone()
        c.execute(_any_sql("agent_runtimes_total_count"))
        count_row = c.fetchone()
    total = int(count_row[0] or 0) if count_row else 0
    return (ready_row, total)



def runtime_credential_sample_rows_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("runtime_credentials_619821")]



def vod_session_id_by_repo_any(repo_key: str) -> str:
    if not repo_key:
        return ""
    row = read_one_any("devops_session_vod_id", (str(repo_key),))
    return str(row[0] or "") if row else ""


def chat_conversations_delete_by_im_channel_any(im_channel_id: str) -> int:
    if not im_channel_id:
        return 0
    return exec_any("conversation_delete_by_im_channel", (str(im_channel_id),))


def vod_conversation_delete_by_session_any(agent_session_id: str) -> int:
    if not agent_session_id:
        return 0
    return exec_any("vod_conversation_delete_by_session", (str(agent_session_id),))


def vod_agent_session_ensure_any(session_id: str, repo_key: str, status: str = "idle") -> int:
    if not session_id or not repo_key:
        return 0
    return exec_any("devops_agent_session_insert_vod",
                    (str(session_id), str(repo_key), status))



def issue_bound_scene_rows_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("issue_bound_scene_rows", ())]


def set_issue_scene_cas_any(issue_id, old_scene: str, new_scene: str) -> int:
    return exec_any("issue_scene_set_cas", (new_scene, issue_id, old_scene))


def clear_issue_conversation_ref_any(conv_id: str) -> int:
    if not conv_id:
        return 0
    return exec_any("issue_clear_conversation_ref", (str(conv_id),))



_ISSUE_VCS_QUERIES: dict[str, str] = {
    "issue_vcs_mark_deleted": (
        "UPDATE issue SET vcs_exists=0, vcs_checked_at=datetime('now') WHERE id IN ({ph})"),
    "issue_vcs_mark_restored": (
        "UPDATE issue SET vcs_exists=1, vcs_checked_at=datetime('now') WHERE id IN ({ph})"),
    "issue_vcs_stamp_checked": (
        "UPDATE issue SET vcs_checked_at=datetime('now') WHERE id IN ({ph})"),
}

_ISSUE_VCS_ID_CHUNK = 500


def _issue_vcs_in_stmt(name: str, ids: list) -> tuple[str, tuple]:
    sql = _ISSUE_VCS_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown issue vcs query: {name}")
    return sql.replace("{ph}", ",".join("?" * len(ids))), tuple(ids)


def issue_vcs_index_rows_any(repo_key: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any("issue_vcs_index_rows", (repo_key,))]


def repo_issue_pool_rows(repo_key: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any("repo_issue_pool_rows", (repo_key,))]


def issue_vcs_backfill_repo_keys_any() -> list[str]:
    return [r[0] for r in read_all_any("issue_vcs_backfill_repos", ()) if r[0]]


def issue_vcs_checked_count_any(repo_key: str) -> int:
    row = read_one_any("issue_vcs_checked_count", (repo_key,))
    return int(row[0] or 0) if row else 0


_ISSUE_ID_CHUNK = 500
# SQLite default SQLITE_MAX_VARIABLE_NUMBER=999 (same cap as
# src/domains/insight/observability/log_signatures.py).
_SQLITE_MAX_SQL_VARIABLES = 999


def issue_stage_status_rows(ids, chunk: int = _ISSUE_ID_CHUNK) -> list[tuple]:
    want = [i for i in (ids or []) if i is not None]
    if not want:
        return []
    size = max(1, int(chunk or _ISSUE_ID_CHUNK))
    out: list[tuple] = []
    for i in range(0, len(want), size):
        part = want[i:i + size]
        ph = ",".join(["?"] * len(part))
        with _any_cursor() as c:
            c.execute(f"SELECT id, stage, status FROM issue WHERE id IN ({ph})",
                      tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def issue_latest_agent_nodes_batch(keys, chunk: int = _ISSUE_ID_CHUNK) -> dict[tuple, str]:
    pairs = []
    seen = set()
    for repo_key, num in keys or []:
        rk = str(repo_key or "").strip()
        n = str(num if num is not None else "").strip().lstrip("#")
        if rk and n and (rk, n) not in seen:
            seen.add((rk, n))
            pairs.append((rk, n))
    if not pairs:
        return {}
    from src.domains.runtime.pipeline_status import (
        DEDUP_LEFTOVER_STATUSES,
        SYSTEM_TRACE_EVENT_TYPES,
    )
    ignored = ("admin_action", "assignee_changed", *SYSTEM_TRACE_EVENT_TYPES)
    ign_ph = ",".join("?" for _ in ignored)
    left_ph = ",".join("?" for _ in DEDUP_LEFTOVER_STATUSES)
    filters = (
        f"COALESCE(e.event_type,'') NOT IN ({ign_ph}) "
        f"AND COALESCE(e.status,'') NOT IN ({left_ph}) "
        "AND COALESCE(e.agent_type,'')<>'' "
        "AND e.seq = (SELECT MAX(seq) FROM events e2 WHERE e2.repo_key=e.repo_key "
        "AND e2.issue_id=e.issue_id "
        f"AND COALESCE(e2.event_type,'') NOT IN ({ign_ph}) "
        f"AND COALESCE(e2.status,'') NOT IN ({left_ph}) "
        "AND COALESCE(e2.agent_type,'')<>'')"
    )
    fixed_params = 2 * (len(ignored) + len(DEDUP_LEFTOVER_STATUSES))
    max_chunk = max(1, (_SQLITE_MAX_SQL_VARIABLES - fixed_params) // 3)
    size = max(1, min(int(chunk or _ISSUE_ID_CHUNK), max_chunk))
    out: dict[tuple, str] = {}
    for i in range(0, len(pairs), size):
        part = pairs[i:i + size]
        conds = []
        match_params = []
        for rk, n in part:
            conds.append("(e.repo_key=? AND e.issue_id IN (?,?))")
            match_params.extend([rk, f"#{n}", n])
        sql = (
            "SELECT e.repo_key, e.issue_id, e.agent_type FROM events e "
            f"WHERE ({' OR '.join(conds)}) AND {filters}"
        )
        params = (*match_params, *ignored, *DEDUP_LEFTOVER_STATUSES,
                  *ignored, *DEDUP_LEFTOVER_STATUSES)
        with _any_cursor() as c:
            c.execute(sql, params)
            for repo_key, iid, agent in (c.fetchall() or []):
                rk = str(repo_key or "").strip()
                key = str(iid or "").strip().lstrip("#")
                node = str(agent or "").strip()
                if rk and key and node and (rk, key) not in out:
                    out[(rk, key)] = node
    return out



_TASK_SIDE_QUERIES: dict[str, str] = {
    "task_issue_ids": "SELECT id, issue_id FROM agent_tasks WHERE id IN ({ph})",
    "runtime_credential_display_names": (
        "SELECT id, COALESCE(NULLIF(device_name,''), name, '') FROM runtime_credentials "
        "WHERE id IN ({ph})"),
    "runtime_engine_names": "SELECT id, name FROM agent_runtimes WHERE id IN ({ph})",
}


def _task_side_in_stmt(name: str, ids: list) -> tuple[str, tuple]:
    sql = _TASK_SIDE_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown task side query: {name}")
    return sql.replace("{ph}", ",".join("?" * len(ids))), tuple(ids)


def _task_side_in_rows(name: str, ids, chunk: int) -> list[tuple]:
    want: list = []
    seen: set = set()
    for i in (ids or []):
        if i is None or str(i) == "":
            continue
        key = str(i)
        if key in seen:
            continue
        seen.add(key)
        want.append(i)
    if not want:
        return []
    size = max(1, int(chunk or _ISSUE_ID_CHUNK))
    out: list[tuple] = []
    for i in range(0, len(want), size):
        sql, args = _task_side_in_stmt(name, want[i:i + size])
        with _any_cursor() as c:
            c.execute(sql, args)
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def task_issue_id_rows(ids, chunk: int = _ISSUE_ID_CHUNK) -> list[tuple]:
    return _task_side_in_rows("task_issue_ids", ids, chunk)


def runtime_credential_display_names(ids, chunk: int = _ISSUE_ID_CHUNK) -> list[tuple]:
    return _task_side_in_rows("runtime_credential_display_names", ids, chunk)


def runtime_engine_names(ids, chunk: int = _ISSUE_ID_CHUNK) -> list[tuple]:
    from src.domains.runtime.engine.instances import canonical_engine_exact
    rows = _task_side_in_rows("runtime_engine_names", ids, chunk)
    out: list[tuple] = []
    for rid, name in rows:
        raw = str(name or "")
        out.append((rid, canonical_engine_exact(raw) or raw))
    return out

_PIPELINE_STATUS_QUERIES: dict[str, str] = {
    "pipeline_issue_stage_status": (
        "SELECT stage, status FROM issue WHERE repo_key IN ({repo_ph}) AND issue_number=?"),
    "pipeline_issue_state_stage": (
        "SELECT stage FROM issue_state WHERE repo_key IN ({repo_ph}) AND issue_id=?"),
    "pipeline_segment_task_rows": (
        "SELECT id, event_seq, status, result_text, exit_code, errors, created_at "
        "FROM agent_tasks "
        "WHERE repo_key IN ({repo_ph}) AND event_seq IS NOT NULL "
        "ORDER BY created_at ASC, id ASC"),
    "pipeline_segment_task_rows_by_seq": (
        "SELECT id, event_seq, status, result_text, exit_code, errors, created_at "
        "FROM agent_tasks "
        "WHERE repo_key IN ({repo_ph}) AND event_seq IS NOT NULL AND event_seq IN ({seq_ph}) "
        "ORDER BY created_at ASC, id ASC"),
    "pipeline_latest_task_progress": (
        "SELECT id, event_seq, status, errors, started_at, completed_at, runtime_id, "
        "created_at FROM agent_tasks "
        "WHERE repo_key IN ({repo_ph}) AND event_seq IS NOT NULL "
        "ORDER BY created_at ASC, id ASC"),
    "pipeline_latest_task_progress_by_seq": (
        "SELECT id, event_seq, status, errors, started_at, completed_at, runtime_id, "
        "created_at FROM agent_tasks "
        "WHERE repo_key IN ({repo_ph}) AND event_seq IS NOT NULL AND event_seq IN ({seq_ph}) "
        "ORDER BY created_at ASC, id ASC"),
}

_PIPELINE_STATUS_CHUNK = _ISSUE_ID_CHUNK


def _pipeline_status_stmt(name: str, repo_keys: list, extra: tuple = (),
                          seqs: list | None = None) -> tuple[str, tuple]:
    sql = _PIPELINE_STATUS_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown pipeline status query: {name}")
    sql = sql.replace("{repo_ph}", ", ".join(["?"] * len(repo_keys)))
    params: list = list(repo_keys)
    if seqs is not None:
        sql = sql.replace("{seq_ph}", ", ".join(["?"] * len(seqs)))
        params.extend(seqs)
    params.extend(extra)
    return sql, tuple(params)


def _pipeline_status_rows(name: str, repo_keys: list, extra: tuple = (),
                          seqs: list | None = None,
                          chunk: int = _PIPELINE_STATUS_CHUNK) -> list[tuple]:
    size = max(1, int(chunk or _PIPELINE_STATUS_CHUNK))
    out: list[tuple] = []
    for i in range(0, len(repo_keys), size):
        sql, args = _pipeline_status_stmt(name, repo_keys[i:i + size], extra, seqs)
        with _any_cursor() as c:
            c.execute(sql, args)
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def _created_at_asc_key(value: Any) -> tuple:
    if value is None:
        return (0, "")
    return (1, value)


def _id_asc_key(value: Any) -> tuple:
    if isinstance(value, (int, float)):
        return (0, float(value), "")
    return (1, 0.0, str(value if value is not None else ""))


def issue_business_stage_status_any(repo_keys, issue_number) -> tuple[str, str]:
    keys = list(repo_keys or [])
    if not keys:
        return ("", "")
    for row in _pipeline_status_rows("pipeline_issue_stage_status", keys, (str(issue_number),)):
        return (row[0] or "", row[1] or "")
    return ("", "")


def issue_state_stage_any(repo_keys, issue_id) -> str:
    keys = list(repo_keys or [])
    if not keys:
        return ""
    for row in _pipeline_status_rows("pipeline_issue_state_stage", keys, (str(issue_id),)):
        return row[0] or ""
    return ""


def segment_task_rows_any(repo_keys, seqs=None) -> list[tuple]:
    keys = list(repo_keys or [])
    if not keys:
        return []
    if seqs is None:
        want = None
        name = "pipeline_segment_task_rows"
    else:
        want = [s for s in seqs if s]
        if not want:
            return []
        name = "pipeline_segment_task_rows_by_seq"
    rows = _pipeline_status_rows(name, keys, (), want)
    rows.sort(key=lambda r: (_created_at_asc_key(r[6]), _id_asc_key(r[0])))
    return [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]


def latest_task_progress_rows_any(repo_keys, seqs=None) -> list[tuple]:
    keys = list(repo_keys or [])
    if not keys:
        return []
    if seqs is None:
        want = None
        name = "pipeline_latest_task_progress"
    else:
        want = [s for s in seqs if s]
        if not want:
            return []
        name = "pipeline_latest_task_progress_by_seq"
    rows = _pipeline_status_rows(name, keys, (), want)
    rows.sort(key=lambda r: (_created_at_asc_key(r[7]), _id_asc_key(r[0])))
    return [(r[0], r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows]



_LATEST_MSG_WARN_WINDOW_DEFAULT = 600.0
_LATEST_MSG_WARN_MAX_KEYS_DEFAULT = 1024
_LATEST_MSG_WARN_MAX_KEYS_CEILING = 65536
_now = time.monotonic
_latest_msg_warn_deduper: WindowDeduper | None = None
_latest_msg_warn_deduper_limits: tuple[float, int] | None = None


def _positive_env(name: str, default, convert):
    import math
    import os as _os
    try:
        v = convert(_os.environ.get(name, ""))
        finite = math.isfinite(float(v))
    except (TypeError, ValueError, OverflowError):
        return default
    return v if finite and v > 0 else default


def _latest_msg_warn_window_s() -> float:
    return _positive_env("GRAPE_LATEST_MSG_WARN_WINDOW",
                         _LATEST_MSG_WARN_WINDOW_DEFAULT, float)


def _latest_msg_warn_max_keys() -> int:
    max_keys = _positive_env("GRAPE_LATEST_MSG_WARN_MAX_KEYS",
                             _LATEST_MSG_WARN_MAX_KEYS_DEFAULT,
                             lambda s: int(float(s)))
    return min(max_keys, _LATEST_MSG_WARN_MAX_KEYS_CEILING)


def _latest_msg_warn_deduper_for(window: float, max_keys: int) -> WindowDeduper:
    global _latest_msg_warn_deduper, _latest_msg_warn_deduper_limits
    limits = (window, max_keys)
    if _latest_msg_warn_deduper is None or _latest_msg_warn_deduper_limits != limits:
        _latest_msg_warn_deduper = WindowDeduper(
            window_seconds=window, clock=lambda: _now(), max_keys=max_keys)
        _latest_msg_warn_deduper_limits = limits
    return _latest_msg_warn_deduper


def _warn_latest_task_messages(task_id: str, exc: BaseException) -> None:
    deduper = _latest_msg_warn_deduper_for(
        _latest_msg_warn_window_s(), _latest_msg_warn_max_keys())
    if not deduper.note(task_id).emit_full:
        return
    log.warning(f"latest_task_messages: query failed task={task_id}: {exc} "
                f"{db_registry.conn_facts('runtime')}")


def _clear_latest_task_messages_warn(task_id: str) -> None:
    if _latest_msg_warn_deduper is not None:
        _latest_msg_warn_deduper.reset(task_id)


def latest_task_messages(task_id, limit: int = 200) -> list[dict]:
    if not task_id:
        return []
    _sql = ("SELECT type, tool, input_json, content, created_at, seq FROM task_messages "
            "WHERE task_id=? ORDER BY seq DESC LIMIT ?")
    try:
        with _any_cursor() as c:
            c.execute(_sql, (task_id, int(limit)))
            rows = c.fetchall() or []
    except Exception as exc:
        _warn_latest_task_messages(task_id, exc)
        return []
    _clear_latest_task_messages_warn(task_id)
    out = [{"type": r[0], "tool": r[1], "input_json": r[2], "content": r[3],
            "created_at": r[4], "seq": r[5]} for r in rows]
    out.reverse()
    return out


def runtime_snapshot(runtime_id) -> dict:
    if not runtime_id:
        return {}
    try:
        return get_runtime(int(runtime_id)) or {}
    except Exception:
        return {}


def apply_issue_vcs_existence_any(deleted_ids: list, restored_ids: list,
                                  stamped_ids: list) -> int:
    total = 0
    with _any_tx() as c:
        for name, ids in (("issue_vcs_mark_deleted", deleted_ids),
                          ("issue_vcs_mark_restored", restored_ids),
                          ("issue_vcs_stamp_checked", stamped_ids)):
            for start in range(0, len(ids), _ISSUE_VCS_ID_CHUNK):
                part = list(ids[start:start + _ISSUE_VCS_ID_CHUNK])
                if not part:
                    continue
                sql, params = _issue_vcs_in_stmt(name, part)
                cur = c.execute(sql, params)
                total += int(getattr(cur, "rowcount", 0) or 0)
    return total




def backfill_issue_user_id_by_login(repo_key: str, login: str, user_id: Any,
                                    limit: int = 100, max_pages: int = 10) -> int:
    rk = str(repo_key or "").strip()
    login_s, uid = str(login or "").strip(), str(user_id or "").strip()
    if not rk or not login_s or uid in ("", "0"):
        return 0
    size = max(1, min(int(limit or 100), 500))
    total = 0
    for _ in range(max(1, int(max_pages or 1))):
        try:
            rows = read_all_any("issue_unattributed_by_login",
                                (rk, login_s, login_s, size))
        except Exception as exc:
            log.warning(f"attribution backfill candidates failed (repo={rk!r}, login={login_s!r}): {exc}")
            return total
        ids = [r[0] for r in (rows or []) if r and r[0] is not None]
        if not ids:
            return total
        try:
            marks = ",".join("?" for _ in ids)
            sql = ("UPDATE issue SET user_id=? WHERE id IN (" + marks + ") "
                   "AND (user_id IS NULL OR user_id='' OR user_id='0')")
            with _any_tx() as c:
                cur = c.execute(sql, (uid, *ids))
                _changed = int(getattr(cur, "rowcount", 0) or 0)
                total += _changed
            if _changed:
                try:
                    from src.domains.mgmt.public import log_audit
                    log_audit(
                        "issue_user_id_backfill",
                        user_id=uid,
                        detail={
                            "repo_key": str(rk or ""),
                            "login": str(login_s or ""),
                            "user_id": str(uid),
                            "updated": int(_changed),
                            "source": "runtime_public_backfill_issue_user_id_by_login",
                        },
                    )
                except Exception as _au:
                    log.error(
                        f"attribution backfill audit failed (repo={rk!r}, login={login_s!r}): {_au}"
                    )
        except Exception as exc:
            log.warning(f"attribution backfill write failed (repo={rk!r}, login={login_s!r}): {exc}")
            return total
        if len(ids) < size:
            return total
    return total



_A2A_EVENT_STATUSES = frozenset({"queued", "dispatched", "running", "completed",
                                 "failed", "cancelled", "timeout"})

A2A_ACTIVE_STATUS = ("running", "dispatched")

_A2A_EVENT_QUERIES: dict[str, str] = {
    "a2a_active_event_rows": (
        "SELECT seq, agent_type, status, created_at, scene_id FROM events "
        "WHERE repo_key=? AND issue_id=? AND event_type='a2a_event' "
        "AND status IN ({ph}) ORDER BY seq DESC LIMIT ?"),
    "a2a_active_dup_rows": (
        "SELECT seq, created_at, status, scene_id, payload FROM events "
        "WHERE repo_key=? AND issue_id=? AND event_type='a2a_event' "
        "AND agent_type=? AND status IN ({ph}) ORDER BY seq DESC LIMIT ?"),
}


def _a2a_event_stmt(name: str, statuses) -> tuple[str, list[str]]:
    sql = _A2A_EVENT_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown a2a event query: {name}")
    wanted: list[str] = []
    for raw in (statuses or ()):
        val = str(raw or "").strip()
        if val in _A2A_EVENT_STATUSES and val not in wanted:
            wanted.append(val)
    return sql.replace("{ph}", ",".join(["?"] * len(wanted))), wanted


def a2a_active_event_rows(repo_key: str, issue_id: str,
                          statuses=A2A_ACTIVE_STATUS,
                          limit: int = 50) -> list[tuple]:
    sql, wanted = _a2a_event_stmt("a2a_active_event_rows", statuses)
    if not wanted:
        return []
    with _any_cursor() as c:
        c.execute(sql, (repo_key, issue_id, *wanted, max(1, int(limit or 50))))
        return [tuple(r) for r in (c.fetchall() or [])]


def a2a_active_dup_rows(repo_key: str, issue_id: str, agent_type: str,
                        statuses=A2A_ACTIVE_STATUS,
                        limit: int = 20) -> list[tuple]:
    sql, wanted = _a2a_event_stmt("a2a_active_dup_rows", statuses)
    if not wanted:
        return []
    with _any_cursor() as c:
        c.execute(sql, (repo_key, issue_id, agent_type, *wanted,
                        max(1, int(limit or 20))))
        return [tuple(r) for r in (c.fetchall() or [])]


def a2a_window_dedup_rows(repo_key: str, issue_id: str, agent_type: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any(
        "a2a_window_dedup_rows", (repo_key, issue_id, agent_type))]


def a2a_previous_event_row(repo_key: str, issue_id: str, agent_type: str,
                           before_seq: int) -> tuple | None:
    row = read_one_any(
        "a2a_previous_event_row",
        (repo_key, issue_id, agent_type, int(before_seq or 0)))
    return tuple(row) if row else None


def a2a_storm_event_times(repo_key: str, issue_id: str, agent_type: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any(
        "a2a_storm_event_times", (repo_key, issue_id, agent_type))]


def a2a_storm_skip_rows(repo_key: str, issue_id: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any(
        "a2a_storm_skip_rows", (repo_key, issue_id))]



_RUNTIME_ID_CHUNK = 400


def runtimes_credential_ids_any(ids) -> dict[int, int]:
    vals = [int(x) for x in (ids or [])]
    out: dict[int, int] = {}
    for start in range(0, len(vals), _RUNTIME_ID_CHUNK):
        chunk = vals[start:start + _RUNTIME_ID_CHUNK]
        ph = ", ".join(["?"] * len(chunk))
        with _any_cursor() as c:
            c.execute(f"SELECT id, credential_id FROM agent_runtimes WHERE id IN ({ph})",
                      tuple(chunk))
            for r in (c.fetchall() or []):
                out[int(r[0])] = int(r[1] or 0)
    return out


_PLUGIN_COVERAGE_ENGINE_COLS = (
    "id, name, display_name, status, healthy, last_seen_at")


def plugin_coverage_engine_rows_any(cred_ids) -> list[tuple]:
    vals = [int(x) for x in (cred_ids or []) if x]
    if not vals:
        return []
    rows: dict[int, tuple] = {}
    for start in range(0, len(vals), _RUNTIME_ID_CHUNK):
        chunk = vals[start:start + _RUNTIME_ID_CHUNK]
        ph = ", ".join(["?"] * len(chunk))
        with _any_cursor() as c:
            try:
                has_col = _table_has_column(c, "agent_runtimes", "installed_plugins")
            except Exception as e:
                log.debug(f"agent_runtimes column probe skipped (plugin coverage): {e}")
                has_col = False
            cols = _PLUGIN_COVERAGE_ENGINE_COLS + (", installed_plugins" if has_col else "")
            c.execute(f"SELECT {cols} FROM agent_runtimes"
                      f" WHERE installed=1 AND credential_id IN ({ph})",
                      tuple(chunk))
            for r in (c.fetchall() or []):
                rows[int(r[0])] = tuple(r) if has_col else tuple(r) + (None,)
    return [rows[k] for k in sorted(rows)]


def delete_autopilot_executions_by_task_any(task_id) -> int:
    return exec_any("autopilot_executions_delete_by_task", (int(task_id),))


def set_autopilot_findings_any(exec_id, findings_json: str) -> int:
    return exec_any("autopilot_findings_set", (findings_json, int(exec_id)))


def autopilot_execution_findings_result_any(exec_id) -> tuple | None:
    return read_one_any("autopilot_execution_findings_result", (int(exec_id),))


def autopilot_execution_detail_any(exec_id) -> tuple | None:
    return read_one_any("autopilot_execution_detail", (int(exec_id),))


def skill_display_name_official_any(skill_name: str) -> str:
    if not skill_name:
        return ""
    row = read_one_any("skill_display_name_official", (skill_name,))
    return str(row[0] or "") if row else ""


def skill_display_name_by_id_any(skill_id) -> str | None:
    row = read_one_any("skill_display_name_by_id", (int(skill_id),))
    return None if row is None else str(row[0] or "")


def skill_display_name_by_scope_any(skill_name: str, scope: str, owner_id: str) -> str | None:
    row = read_one_any("skill_display_name_by_scope", (skill_name, scope, owner_id))
    return None if row is None else str(row[0] or "")


def skill_active_display_rows_any() -> list:
    return read_all_any("skill_active_display_rows")


def skill_agent_type_by_priority_any(skill_name: str, repo_key: str = "") -> str:
    if not skill_name:
        return ""
    row = read_one_any("skill_agent_type_by_priority", (skill_name, repo_key or ""))
    return str(row[0] or "") if row else ""


def skill_rebind_candidate_rows_any(skill_name: str, repo_key: str,
                                    agent_type: str = "", limit: int = 5) -> list[tuple]:
    if not skill_name:
        return []
    if agent_type:
        rows = read_all_any("skill_rebind_candidates_typed",
                            (skill_name, repo_key, agent_type, int(limit)))
    else:
        rows = read_all_any("skill_rebind_candidates", (skill_name, repo_key, int(limit)))
    return [tuple(r) for r in rows]


def get_meta_value_any(key: str) -> str:
    row = read_one_any("meta_value", (key,))
    return (row[0] or "") if row else ""


def set_meta_value_any(key: str, value: str) -> None:
    with _any_cursor(write=True) as c:
        c.execute(_any_sql("meta_upsert"), (key, value))


def set_meta_if_absent(key: str, value: str) -> bool:
    return exec_any("meta_insert_absent", (key, value)) > 0


def set_meta_values_any(items) -> int:
    pairs = [(str(k), "" if v is None else str(v)) for k, v in (items or []) if str(k or "")]
    if not pairs:
        return 0
    with _any_tx() as c:
        for key, value in pairs:
            c.execute(_any_sql("meta_insert_absent"), (key, value))
            c.execute(_any_sql("meta_upsert_update"), (value, key))
    return len(pairs)


def merge_meta_json_any(key: str, patch: dict, base: dict | None = None,
                        extra: dict | None = None) -> dict:
    extra_pairs = [(str(k), str(v)) for k, v in (extra or {}).items()
                   if str(k or "") and str(v or "")]
    with _any_tx() as c:
        c.execute(_any_sql("meta_value"), (key,))
        row = c.fetchone()
        merged = dict(base or {})
        raw = (row[0] or "") if row else ""
        if raw:
            try:
                loaded = json.loads(raw)
            except Exception as exc:
                log.debug(f"meta json parse failed: {key}: {exc}")
                loaded = None
            if isinstance(loaded, dict):
                merged.update(loaded)
        merged.update(patch or {})
        payload = json.dumps(merged, ensure_ascii=False)
        c.execute(_any_sql("meta_insert_absent"), (key, payload))
        c.execute(_any_sql("meta_upsert_update"), (payload, key))
        for extra_key, extra_value in extra_pairs:
            c.execute(_any_sql("meta_insert_absent"), (extra_key, extra_value))
            c.execute(_any_sql("meta_upsert_update"), (extra_value, extra_key))
    return merged


def mutate_meta_json_any(key: str, mutator) -> dict:
    with _any_tx() as c:
        c.execute(_any_sql("meta_value"), (key,))
        row = c.fetchone()
        raw = (row[0] or "") if row else ""
        loaded = {}
        if raw:
            try:
                parsed = json.loads(raw)
            except Exception as exc:
                log.debug(f"meta json parse failed: {key}: {exc}")
                parsed = None
            if isinstance(parsed, dict):
                loaded = parsed
        result = mutator(loaded)
        if not isinstance(result, dict):
            result = {}
        payload = json.dumps(result, ensure_ascii=False)
        c.execute(_any_sql("meta_insert_absent"), (key, payload))
        c.execute(_any_sql("meta_upsert_update"), (payload, key))
    return result


_FEATURED_SKILL_COLS = ("id", "skill_name", "display_name", "description", "agent_type",
                        "is_featured", "like_count", "category_id",
                        "cat_l1_id", "cat_l2_id", "tags", "summary")


def _featured_skill_row(r) -> dict[str, Any]:
    return {"id": r[0], "skill_name": r[1], "display_name": r[2] or r[1],
            "description": r[3] or "", "agent_type": r[4] or "",
            "is_featured": r[5], "like_count": r[6], "category_id": r[7] or 0,
            "cat_l1_id": (r[8] if len(r) > 8 else 0) or 0,
            "cat_l2_id": (r[9] if len(r) > 9 else 0) or 0,
            "tags": (r[10] if len(r) > 10 else "") or "",
            "summary": (r[11] if len(r) > 11 else "") or ""}


def list_featured_skills_any(ordered_ids: list[int] | None = None, limit: int = 5) -> list[dict]:
    lim = max(0, int(limit))
    if not lim:
        return []
    sel = (f"SELECT {', '.join(_FEATURED_SKILL_COLS)} FROM skill "
           "WHERE is_active=1 AND is_featured=1 AND scope='official'")
    out: list[dict] = []
    with _any_cursor() as c:
        if ordered_ids:
            ids = [int(i) for i in ordered_ids]
            ph = ",".join(["?"] * len(ids))
            c.execute(f"{sel} AND id IN ({ph})", tuple(ids))
            rows = {r[0]: r for r in c.fetchall()}
            for item_id in ids:
                r = rows.get(item_id)
                if r:
                    out.append(_featured_skill_row(r))
            if len(out) < lim:
                c.execute(f"{sel} AND id NOT IN ({ph}) ORDER BY like_count DESC", tuple(ids))
                out.extend(_featured_skill_row(r) for r in c.fetchall())
        else:
            c.execute(f"{sel} ORDER BY like_count DESC LIMIT ?", (lim,))
            out = [_featured_skill_row(r) for r in c.fetchall()]
    return out[:lim]




def _rk_scope(repo_keys, org_id: int = 0, column: str = "repo_key") -> tuple[str, list[Any]]:
    sql = ""
    args: list[Any] = []
    keys = [str(k) for k in (repo_keys or []) if k]
    if keys:
        sql += f" AND {column} IN ({','.join(['?'] * len(keys))})"
        args.extend(keys)
    if org_id:
        sql += " AND org_id=?"
        args.append(int(org_id))
    return sql, args


def query_events_any(select: str, where: str = "", params: tuple = (), order_by: str = "",
                     limit: int = 0, offset: int = 0) -> list[tuple]:
    _check_select(select)
    if where:
        _check_where(where)
    sql = f"SELECT {select} FROM events"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit:
        sql += f" LIMIT {int(limit)}"
        if offset:
            sql += f" OFFSET {int(offset)}"
    with _any_cursor() as c:
        c.execute(sql, params)
        return [tuple(r) for r in (c.fetchall() or [])]


def event_dashboard_metrics(repo_keys, week_cutoff: str = "") -> dict[str, Any]:
    where = "repo_key IN (" + ",".join(["?"] * max(1, len(repo_keys))) + ")"
    args = tuple(str(k) for k in repo_keys)
    out: dict[str, Any] = {"total_issues": 0, "completed": 0, "failed": 0,
                           "events_week": 0, "avg_duration": None}
    with _any_cursor() as c:
        c.execute(
            "SELECT COUNT(DISTINCT CASE WHEN issue_id IS NOT NULL AND issue_id<>''"
            " THEN issue_id END),"
            " COALESCE(SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END),0),"
            " COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END),0),"
            " COALESCE(SUM(CASE WHEN created_at IS NOT NULL AND created_at >= ?"
            " THEN 1 ELSE 0 END),0),"
            " AVG(CASE WHEN status='completed' AND duration IS NOT NULL AND duration > 0"
            " THEN duration END)"
            f" FROM events WHERE {where}", (week_cutoff,) + args)
        row = c.fetchone() or (0, 0, 0, 0, None)
        out["total_issues"] = int(row[0] or 0)
        out["completed"] = int(row[1] or 0)
        out["failed"] = int(row[2] or 0)
        out["events_week"] = int(row[3] or 0)
        out["avg_duration"] = row[4]
    return out


def dashboard_issue_status_counts(repo_keys=(), org_id: int = 0) -> list[tuple]:
    where, args = _rk_scope(repo_keys, org_id)
    with _any_cursor() as c:
        c.execute(
            "SELECT t.status, COUNT(*) FROM ("
            " SELECT issue_id, MAX(id) as max_id FROM agent_tasks"
            " WHERE issue_id IS NOT NULL AND issue_id <> ''" + where +
            " GROUP BY issue_id) latest JOIN agent_tasks t ON t.id = latest.max_id"
            " GROUP BY t.status", tuple(args))
        return [tuple(r) for r in (c.fetchall() or [])]


_WORKER_COLS = ("id, name, device_name, status, last_seen_at, last_ip, "
                "cpu_percent, memory_percent, disk_percent, tmp_percent, "
                "bandwidth_percent, bandwidth_mbps, load_avg, owner_name")


def dashboard_workers(stale_cutoff: str, org_id: int = 0, uname: str = "",
                      repo_key: str = "", repo: str = "") -> list[tuple]:
    base = (f"SELECT {_WORKER_COLS} FROM runtime_credentials WHERE status != 'revoked' "
            "AND last_seen_at IS NOT NULL AND last_seen_at >= ?")
    if org_id:
        sql = base + " AND org_id=? ORDER BY id"
        args: tuple = (stale_cutoff, int(org_id))
    elif repo:
        sql = base + (" AND (scope='global' OR (scope='user' AND owner_name=?) "
                      "OR repo_key=? OR repo_key=?) ORDER BY id")
        args = (stale_cutoff, uname, repo_key, repo)
    else:
        sql = base + " AND (scope='global' OR (scope='user' AND owner_name=?)) ORDER BY id"
        args = (stale_cutoff, uname)
    with _any_cursor() as c:
        c.execute(sql, args)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_runtimes_with_credential(org_id: int = 0) -> list[tuple]:
    sql = ("SELECT ar.id, ar.name, ar.credential_id, ar.status, ar.last_seen_at, ar.provider, "
           "ar.healthy, ar.busy_slots, ar.max_concurrent, ar.version, "
           "rc.name AS rc_name, rc.device_name, rc.status AS cred_status, rc.id AS cred_pk, "
           "ar.host_name, ar.probe_status, ar.probe_latency, ar.probe_last, ar.probe_error, "
           "ar.org_id FROM agent_runtimes ar "
           "LEFT JOIN runtime_credentials rc ON ar.credential_id = rc.id")
    args: tuple = ()
    if org_id:
        sql += " WHERE ar.org_id=?"
        args = (int(org_id),)
    sql += " ORDER BY ar.id"
    with _any_cursor() as c:
        c.execute(sql, args)
        return [tuple(r) for r in (c.fetchall() or [])]


def credential_brief(cred_id) -> tuple | None:
    with _any_cursor() as c:
        c.execute("SELECT name, device_name FROM runtime_credentials WHERE id=?", (cred_id,))
        row = c.fetchone()
        return tuple(row) if row else None


def credential_scope_owner(cred_id) -> tuple | None:
    with _any_cursor() as c:
        c.execute("SELECT scope, owner_name FROM runtime_credentials WHERE id=?", (cred_id,))
        row = c.fetchone()
        return tuple(row) if row else None


def credential_scope_owners(cred_ids) -> dict:
    ids = sorted({int(x) for x in (cred_ids or []) if int(x or 0) > 0})
    if not ids:
        return {}
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute("SELECT id, scope, owner_name FROM runtime_credentials "
                  "WHERE id IN (" + ph + ")", tuple(ids))
        return {int(r[0]): (r[1], r[2]) for r in (c.fetchall() or []) if r}


def runtime_credential_alert_owners(credential_ids) -> dict[int, tuple[str, str, str]]:
    ids = sorted({int(x) for x in (credential_ids or []) if int(x or 0) > 0})
    if not ids:
        return {}
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(
            "SELECT id, COALESCE(scope,''), COALESCE(owner_name,''), COALESCE(repo_key,'') "
            "FROM runtime_credentials WHERE id IN (" + ph + ")",
            tuple(ids))
        return {
            int(r[0]): (str(r[1] or ""), str(r[2] or ""), str(r[3] or ""))
            for r in (c.fetchall() or []) if r
        }


def runtime_credential_owner_context(cred_id) -> dict:
    try:
        _cid = int(cred_id)
    except (TypeError, ValueError):
        return {}
    if _cid <= 0:
        return {}
    with _any_cursor() as c:
        try:
            c.execute("SELECT scope, owner_name, org_id FROM runtime_credentials WHERE id=?",
                      (_cid,))
            row = c.fetchone()
        except Exception:
            c.execute("SELECT scope, owner_name FROM runtime_credentials WHERE id=?", (_cid,))
            row = c.fetchone()
            if not row:
                return {}
            return {"scope": str(row[0] or ""), "owner_name": str(row[1] or ""),
                    "org_id": ""}
    if not row:
        return {}
    return {"scope": str(row[0] or ""), "owner_name": str(row[1] or ""),
            "org_id": str(row[2] or "")}


def task_event_map() -> list[tuple]:
    with _any_cursor() as c:
        c.execute("SELECT issue_id, event_seq, id, runtime_id FROM agent_tasks "
                  "WHERE issue_id IS NOT NULL AND issue_id <> ''")
        return [tuple(r) for r in (c.fetchall() or [])]


def runtime_device_map() -> list[tuple]:
    with _any_cursor() as c:
        c.execute("SELECT ar.id, ar.name, ar.credential_id, rc.device_name, ar.host_name "
                  "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc "
                  "ON ar.credential_id = rc.id")
        return [tuple(r) for r in (c.fetchall() or [])]


def runtime_locality(runtime_id) -> tuple | None:
    row = read_one_any("runtime_locality", (runtime_id,))
    return tuple(row) if row else None


def runtime_engine_name(runtime_id) -> str:
    row = read_one_any("runtime_engine_name", (runtime_id,))
    return str(row[0] or "") if row else ""


def agent_sessions_with_runtime(repo_keys) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT s.agent_type, r.name, s.status, s.last_active_at, s.enable, "
            "COALESCE(rc.status,'') FROM devops_agent_session s "
            "LEFT JOIN agent_runtimes r ON s.runtime_id=r.id "
            "LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
            f"WHERE s.repo_key IN ({ph}) ORDER BY s.agent_type", tuple(keys))
        return [tuple(r) for r in (c.fetchall() or [])]


def efficiency_issue_contrib(repo_keys) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT COALESCE(NULLIF(created_by,''), '') AS creator,"
            " COALESCE(assignee,'') AS assignee, COALESCE(user_id,0),"
            " COUNT(*), SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END)"
            f" FROM issue WHERE repo_key IN ({ph}) AND is_subtask_mode=0"
            " GROUP BY creator, assignee, COALESCE(user_id,0)", tuple(keys))
        return [tuple(r) for r in (c.fetchall() or [])]


def task_attribution_row_any(task_id: str):
    tid = str(task_id or "")
    if not tid:
        return None
    row = read_one_any("task_attribution_by_id", (tid,))
    if isinstance(row, dict):
        return (row.get("repo_key"), row.get("agent_type"), row.get("runtime_id"),
                row.get("user_id"), row.get("issue_id"))
    return row


def _bounded_read_timeout(c, seconds: int = 30):
    """只读统计查询的超时兜底（Issue #6084 C 档，MySQL only）。

    生产实测：agent_tasks 报表口径长查询执行 569s+ 仍无上限
    （实例 max_execution_time=0）→ 长期占用连接与临时表空间，触发
    P2「数据库长查询」告警。报表/归属链这类**只读聚合**查询挂上会话级
    上限后，最坏退化成一次失败重试，而不是拖死整条连接。

    降级约定（与 event_store._bounded_lock_wait 同款）：
    - SET 被拒（权限/方言/连接异常）不抛、不吞掉整条查询——退化成无上限
      继续跑（报表可用性优先，索引才是本 Issue 的主修复）；
    - 还原失败升 WARNING：连接随后可能被复用，残留超时会误伤后续语句；
    - SQLite 短路（无该会话变量）；MySQL 还原值取执行 SET 前读到的
      @@SESSION.max_execution_time（读不到按 0 恢复）。
    """
    from contextlib import contextmanager

    @contextmanager
    def _guard():
        try:
            from src.kernel.session_manager import _is_mysql_backend
            if not _is_mysql_backend():
                yield
                return
        except Exception:
            yield
            return
        prev = None
        try:
            row = c.execute("SELECT @@SESSION.max_execution_time").fetchone()
            prev = int(row[0]) if row and row[0] is not None else None
        except Exception as e:
            log.debug(f"read max_execution_time failed: {e}")
        try:
            c.execute(f"SET SESSION max_execution_time={int(seconds)}")
        except Exception as e:
            log.warning(f"bound max_execution_time skipped (degrade to unbounded): {e}")
            yield
            return
        try:
            yield
        finally:
            restore_to = int(prev if prev is not None else 0)
            try:
                c.execute(f"SET SESSION max_execution_time={restore_to}")
            except Exception as e:
                log.warning(
                    f"restore max_execution_time={restore_to} failed, this connection "
                    f"keeps the bounded timeout until reconnect: {e}")

    return _guard()


_PROBE_TASK_ID_CHUNK = 500
_PROBE_KEY_CHUNK = 250


def _issue_number_from_task_issue_id(iid):
    """agent_tasks.issue_id（'#123'）→ issue.issue_number（int）；非规范形态返回 None。

    改写前 SQL 用 ``CAST(SUBSTR(t.issue_id,2) AS INTEGER)``，MySQL/SQLite 都会
    取**前导数字前缀**：'#123x'→123、'123'→23、'#-5'→-5。本实现改为严格
    ``'#' + 纯 ASCII 数字`` 口径：任务行 issue_id 写入侧恒为 '#<issue_number>'，
    非规范形态按「无归属」处理（None），不再像 CAST 那样把 '123' 误算成
    23 号 issue、把 '#-5' 当成负数编号去错配别的行。差异面见
    独立测试仓用例
    ``test_issue_id_parse_contract_and_cast_substr_divergence``。
    """
    if not iid:
        return None
    s = str(iid)
    if not s.startswith("#"):
        return None
    digits = s[1:]
    if not (digits.isascii() and digits.isdigit()):
        return None
    return int(digits)


def _probe_issue_rows_by_repo_issue(c, keys):
    """Issue #6084 B：按 (repo_key, issue_number) 批量探测 issue 归属行。

    Spec B 口径——跨表统计查询**禁止在 join 条件里做跨类型换算**
    （原 CAST(SUBSTR(t.issue_id,2)) 让 issue.issue_number（整型）×
    agent_tasks.issue_id（"#123" 字符串）的关联无法命中两侧索引，agent_tasks
    侧 type=ALL + Using temporary）。改由 Python 侧把任务行的 issue_id 规范成
    '#'+issue_number 组键，对 issue 表按唯一索引 idx_tasks_repo_issue
    (repo_key, issue_number) 等值批量探测，分块 _PROBE_KEY_CHUNK/批
    （每键 2 占位符 → 500 变量，老 SQLite 999 上限内）。

    返回 {(repo_key, issue_number): (created_by, assignee, user_id,
    is_subtask_mode, issue.id)}；未命中的键不出现在结果里（LEFT JOIN 语义：
    调用方对缺失键取 NULL 行）。
    """
    out: dict[tuple, tuple] = {}
    if not keys:
        return out
    for i in range(0, len(keys), _PROBE_KEY_CHUNK):
        part = keys[i:i + _PROBE_KEY_CHUNK]
        params: list = []
        for rk, num in part:
            params.extend((rk, num))
        pairs = " OR ".join("(repo_key=? AND issue_number=?)" for _ in part)
        c.execute(
            "SELECT repo_key, issue_number, created_by, assignee, user_id, "
            f"is_subtask_mode, id FROM issue WHERE {pairs}", params)
        for rk, num, created_by, assignee, uid, is_sub, iid in (c.fetchall() or []):
            out[(str(rk), int(num))] = (created_by, assignee, uid, is_sub, iid)
    return out


def _task_issue_rows_by_id(c, task_ids) -> list[tuple]:
    """agent_tasks 轻量行 (id, repo_key, issue_id)——id 集合定位（索引 friendly）。

    WHERE id IN (...)：id 是主键，等值集合查找不扫全表；行集与原 JOIN 驱动侧
    完全一致（原先也是 t.id IN (...) 驱动）。分块 _PROBE_TASK_ID_CHUNK/批。
    """
    out: list[tuple] = []
    for i in range(0, len(task_ids), _PROBE_TASK_ID_CHUNK):
        part = [t for t in task_ids[i:i + _PROBE_TASK_ID_CHUNK]]
        ph = ",".join(["?"] * len(part))
        c.execute(
            f"SELECT id, repo_key, issue_id FROM agent_tasks WHERE id IN ({ph})",
            tuple(part))
        out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def _task_issue_attribution_rows(c, task_rows) -> list[tuple]:
    """两步探测的第二步：把 agent_tasks 轻量行回填成归属链行。

    组键与回填共用 ``_issue_number_from_task_issue_id``（单一解析口径，避免
    「组键用一套、回填用另一套」的错配）。issue 探测段包只读超时兜底。
    列序与原 LEFT JOIN 查询逐字一致：孤儿任务 issue 侧列全 None、
    user_id 列 COALESCE(...,0) 保持 0 口径。
    """
    keys = set()
    for _tid, rk, iid in task_rows:
        num = _issue_number_from_task_issue_id(iid)
        if num is not None:
            keys.add((str(rk), num))
    with _bounded_read_timeout(c):
        issue_map = _probe_issue_rows_by_repo_issue(c, sorted(keys))
    out: list[tuple] = []
    for tid, rk, iid in task_rows:
        num = _issue_number_from_task_issue_id(iid)
        hit = issue_map.get((str(rk), num)) if num is not None else None
        if hit is None:
            out.append((tid, None, None, 0, None, None))
        else:
            created_by, assignee, uid, is_sub, iid_col = hit
            out.append((tid, created_by, assignee,
                        uid if uid is not None else 0, is_sub, iid_col))
    return out


def task_issue_attribution(task_ids) -> list[tuple]:
    """任务 → 需求归属链 (task_id, created_by, assignee, user_id, is_subtask_mode, issue_id)。

    Issue #6084 B：改两步探测（先按 id 取任务轻量行，再按 (repo_key,
    issue_number) 批量探测 issue），消除 SQL 里 CAST(SUBSTR(...)) 跨类型
    换算 join；分块见 _PROBE_TASK_ID_CHUNK / _PROBE_KEY_CHUNK（SQLite 变量
    上限），返回顺序与入参一致。
    列序与原 LEFT JOIN 查询逐字一致（调用方按下标解包）：孤儿任务（issue
    无行）issue 侧列全 NULL、user_id 列 COALESCE(...,0) 保持 0 口径。
    """
    ids = [int(t) for t in (task_ids or [])]
    if not ids:
        return []
    with _any_cursor() as c:
        with _bounded_read_timeout(c):
            task_rows = _task_issue_rows_by_id(c, ids)
        return _task_issue_attribution_rows(c, task_rows)



_EFFICIENCY_CHUNK = 500


def efficiency_issue_rows(repo_keys, cursor: Any = None) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    out: list[tuple] = []
    with _owner_cursor(cursor) as c:
        for i in range(0, len(keys), _EFFICIENCY_CHUNK):
            part = keys[i:i + _EFFICIENCY_CHUNK]
            ph = ",".join(["?"] * len(part))
            c.execute(
                "SELECT status, created_at, completed_at, created_by, assignee, user_id"
                f" FROM issue WHERE repo_key IN ({ph}) AND is_subtask_mode=0", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def efficiency_issue_detail_rows(repo_keys, cursor: Any = None) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    out: list[tuple] = []
    with _owner_cursor(cursor) as c:
        for i in range(0, len(keys), _EFFICIENCY_CHUNK):
            part = keys[i:i + _EFFICIENCY_CHUNK]
            ph = ",".join(["?"] * len(part))
            c.execute(
                "SELECT issue_number, title, status, COALESCE(stage,''), COALESCE(scene_id,''),"
                " created_at, completed_at, COALESCE(created_by,''), COALESCE(assignee,''),"
                " COALESCE(user_id,0)"
                f" FROM issue WHERE repo_key IN ({ph}) AND is_subtask_mode=0", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def efficiency_task_rows(repo_keys, cursor: Any = None) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    out: list[tuple] = []
    with _owner_cursor(cursor) as c:
        for i in range(0, len(keys), _EFFICIENCY_CHUNK):
            part = keys[i:i + _EFFICIENCY_CHUNK]
            ph = ",".join(["?"] * len(part))
            c.execute(
                "SELECT status, started_at, completed_at, agent_type"
                f" FROM agent_tasks WHERE repo_key IN ({ph})", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out



_TRACE_TASK_COLS = ("id", "agent_type", "status", "issue_id", "repo_key", "runtime_id",
                    "event_seq", "created_at", "started_at", "completed_at", "errors",
                    "stderr", "result_text", "trace_id", "pipeline_trace_id")
_TRACE_TASK_SELECT = ", ".join(_TRACE_TASK_COLS)
_TRACE_STEP_COLS = ("seq", "type", "tool", "content", "input_json", "output", "created_at")
_TRACE_EVENT_COLS = ("seq", "event_type", "actor", "issue_id", "title", "status", "created_at")
_TRACE_IN_CHUNK = 500


def _trace_dicts(cols: tuple, rows) -> list[dict[str, Any]]:
    return [dict(zip(cols, r)) for r in (rows or [])]


def trace_unstamped_tasks(limit: int = 5000) -> list[tuple]:
    return [tuple(r) for r in read_all_any("trace_tasks_unstamped", (int(limit),))]


def stamp_task_traces_any(pairs: list[tuple]) -> int:
    if not pairs:
        return 0
    done = 0
    with _any_tx() as c:
        for tid, tid_trace, ptrace in pairs:
            try:
                cur = c.execute(_any_sql("trace_task_stamp"), (tid_trace, ptrace, str(tid)))
                done += int(getattr(cur, "rowcount", 0) or 0)
            except Exception as exc:
                log.debug(f"trace stamp skipped task={tid}: {exc}")
    return done


def pin_task_context_version(task_id: str, version: int) -> bool:
    """Persist a task's first resolved context version (write-once)."""
    if not task_id or version is None:
        return False
    with _any_tx() as c:
        cur = c.execute(_any_sql("task_context_version_set"), (int(version), str(task_id)))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def task_context_version(task_id: str):
    if not task_id:
        return None
    try:
        row = read_one_any("task_context_version_get", (str(task_id),))
        return int(row[0]) if row and row[0] is not None else None
    except Exception as exc:
        log.debug(f"task_context_version lookup skipped task={task_id}: {exc}")
        return None


def trace_tasks_for_trace(trace: str) -> list[dict[str, Any]]:
    t = str(trace or "")
    with _any_cursor() as c:
        c.execute(f"SELECT {_TRACE_TASK_SELECT} FROM agent_tasks "
                  "WHERE trace_id=? OR pipeline_trace_id=? ORDER BY created_at", (t, t))
        return _trace_dicts(_TRACE_TASK_COLS, c.fetchall())


def trace_tasks_for_task(task_id: str) -> list[dict[str, Any]]:
    tid = str(task_id or "")
    if not tid:
        return []
    got = read_one_any("trace_task_trace_ids", (tid,))
    if not got:
        return []
    keys = [k for k in (tid, got[0] or "", got[1] or "") if k]
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT {_TRACE_TASK_SELECT} FROM agent_tasks "
                  f"WHERE trace_id IN ({ph}) OR pipeline_trace_id IN ({ph}) OR id=? "
                  "ORDER BY created_at", tuple(keys + keys + [tid]))
        return _trace_dicts(_TRACE_TASK_COLS, c.fetchall())


def trace_task_steps(task_id: str, limit: "int | None",
                     after_seq: "int | None" = None) -> list[dict[str, Any]]:
    if after_seq is None:
        if limit is None:
            rows = read_all_any("trace_task_messages_all", (str(task_id),))
        else:
            rows = read_all_any("trace_task_messages", (str(task_id), int(limit)))
        return _trace_dicts(_TRACE_STEP_COLS, rows)
    if limit is None:
        rows = read_all_any("trace_task_messages_after_all",
                            (str(task_id), int(after_seq)))
    else:
        rows = read_all_any("trace_task_messages_after",
                            (str(task_id), int(after_seq), int(limit)))
    return _trace_dicts(_TRACE_STEP_COLS, rows)


def ensure_task_user_access(task_id: str, user: dict) -> None:
    from src.domains.runtime.task_access import ensure_task_user_access as _impl

    return _impl(task_id, user)


def trace_runtime_label(runtime_id: int) -> dict[str, str]:
    row = read_one_any("trace_runtime_label", (int(runtime_id),))
    if not row:
        return {}
    return {"engine": str(row[0] or ""), "device": str(row[1] or "")}


def strip_task_diagnostics(errors_raw) -> str:
    from src.domains.runtime.engine.service import _strip_task_diagnostics
    return _strip_task_diagnostics(errors_raw)


def summarize_task_errors(errors_raw, limit: int = 5) -> list[str]:
    _kept = strip_task_diagnostics(errors_raw)
    if not _kept:
        return []
    try:
        _parsed = json.loads(str(_kept))
    except (ValueError, TypeError):
        return [str(_kept)[:500]]
    if isinstance(_parsed, list):
        _out = [str(e)[:500] for e in _parsed if str(e).strip()]
    else:
        _out = [str(_kept)[:500]]
    return _out[:max(0, int(limit))]


def trace_events_by_seq(seqs) -> list[dict[str, Any]]:
    ids = [int(s) for s in (seqs or []) if s]
    if not ids:
        return []
    out: list[dict[str, Any]] = []
    with _any_cursor() as c:
        for i in range(0, len(ids), _TRACE_IN_CHUNK):
            part = ids[i:i + _TRACE_IN_CHUNK]
            ph = ",".join(["?"] * len(part))
            c.execute(f"SELECT {', '.join(_TRACE_EVENT_COLS)} FROM events "
                      f"WHERE seq IN ({ph}) ORDER BY seq", tuple(part))
            out.extend(_trace_dicts(_TRACE_EVENT_COLS, c.fetchall()))
    if len(ids) > _TRACE_IN_CHUNK:
        out.sort(key=lambda r: r["seq"])
    return out



def ensure_issue_card(repo_key: str, issue_number, assignee: str = "",
                      um_column: str = "gitcode_user",
                      title: str = "", description: str = "",
                      creator: str = "") -> bool:
    if read_one_any("issue_card_exists", (repo_key, issue_number)):
        return False
    from src.domains.mgmt import public as _mgmt_uid

    try:
        _uid = _mgmt_uid.mapped_user_id(assignee, um_column=um_column)
    except Exception as exc:
        log.warning(f"ensure_issue_card: user_id lookup failed ({assignee}): {exc}")
        _uid = 0
    _stage = card_stage_for_new_issue(issue_number)
    _created_by = (creator or "").strip() or assignee
    try:
        exec_any("issue_card_ensure_insert_plain",
                 (_uid, assignee, repo_key, issue_number, _stage, title, description, _created_by))
        return True
    except Exception:
        return False

def update_issue_card_fields(repo_key: str, issue_number, fields: dict,
                             touch_updated_at: bool = True) -> int:
    if not fields:
        return 0
    sets = ", ".join(f"{k}=?" for k in fields)
    if touch_updated_at:
        sets += ", updated_at=datetime('now')"
    params = list(fields.values()) + [repo_key, issue_number]
    with _any_cursor(write=True) as c:
        cur = c.execute(f"UPDATE issue SET {sets} WHERE repo_key=? AND issue_number=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)

def _enc_session_token(value: str) -> str:
    if not value:
        return ""
    try:
        from src.domains.mgmt.public import repo_secret_encrypt as _enc

        return _enc(value)
    except Exception as e:
        log.warning(f"_enc_session_token failed, dropping session token: {type(e).__name__}: {e}")
        return ""


def ensure_agent_session(session_id: str, repo_key: str, agent_type: str, runtime_id: int = 0,
                         skill: str = "", skill_id: int = 0, repo_gitcode_token: str = "",
                         status: str = "idle", enable: int = 1,
                         subscribe_events: str = "[]", engine_uid: str = "",
                         uid_written: list | None = None) -> int:
    with _any_cursor(write=True) as c:
        _uid_ready = False
        try:
            _uid_ready = "engine_uid" in {r[1] for r in c.execute(
                "PRAGMA table_info(devops_agent_session)").fetchall()}
        except Exception:
            _uid_ready = False
        if _uid_ready:
            c.execute(_ANY_QUERIES["devops_agent_session_insert_uid"],
                      (session_id, repo_key, agent_type, runtime_id, engine_uid or "",
                       skill, skill_id, _enc_session_token(repo_gitcode_token), status, enable, subscribe_events))
            if uid_written is not None:
                uid_written.append(True)
        else:
            if uid_written is not None:
                uid_written.append(False)
            c.execute(_ANY_QUERIES["devops_agent_session_insert"],
                      (session_id, repo_key, agent_type, runtime_id, skill, skill_id,
                       _enc_session_token(repo_gitcode_token), status, enable, subscribe_events))
        return int(getattr(c, "rowcount", 0) or 0)

def update_agent_session_fields(session_id: str, fields: dict,
                                touch_last_active: bool = True) -> int:
    if not fields:
        return 0
    if "repo_gitcode_token" in fields:
        fields = {**fields,
                  "repo_gitcode_token": _enc_session_token(fields.get("repo_gitcode_token") or "")}
    sets = ", ".join(f"{k}=?" for k in fields)
    if touch_last_active:
        sets += ", last_active_at=datetime('now')"
    params = list(fields.values()) + [session_id]
    with _any_cursor(write=True) as c:
        cur = c.execute(f"UPDATE devops_agent_session SET {sets} WHERE id=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)

def delete_agent_sessions(repo_key: str, agent_type: str = "") -> int:
    if agent_type:
        return exec_any("devops_agent_session_delete_by_repo_agent", (repo_key, agent_type))
    return exec_any("devops_agent_session_delete_by_repo", (repo_key,))

def update_issue_agent_session_fields(session_id: str, fields: dict,
                                      touch_last_active: bool = True) -> int:
    if not fields:
        return 0
    sets = ", ".join(f"{k}=?" for k in fields)
    if touch_last_active:
        sets += ", last_active_at=datetime('now')"
    params = list(fields.values()) + [session_id]
    with _any_cursor(write=True) as c:
        cur = c.execute(f"UPDATE issue_agent_session SET {sets} WHERE id=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)




@contextmanager
def _any_tx():
    if db_registry.uses_own_dsn("runtime"):
        with db_registry.transaction("runtime") as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        try:
            yield c
            _pdb.commit()
        except Exception:
            try:
                _pdb.rollback()
            except Exception as exc:
                log.debug(f"runtime public rollback skipped: {exc}")
            raise


def reconcile_engine_references(runtime_ids: list, keep_id: int = 0, reason: str = "") -> dict:
    from src.domains.runtime.engine.refs_reconcile import reconcile_runtime_references

    with _any_tx() as c:
        return reconcile_runtime_references(c, list(runtime_ids or []), keep_id, reason=reason)


def upsert_chat_config_row(user_id: int, runtime_id: int = 0, skill: str = "",
                           skill_id: int = 0, engine_uid: str = "", plugins=None) -> None:
    sid = f"sess-cfg-{user_id}"
    _plugins_json = json.dumps(list(plugins or []), ensure_ascii=False)
    with _any_tx() as c:
        c.execute(_any_sql("chat_config_delete_others"), (user_id, sid))
        try:
            _cols = {r[1] for r in c.execute(
                "PRAGMA table_info(chat_agent_session)").fetchall()}
        except Exception:
            _cols = set()
        _uid_ready = "engine_uid" in _cols
        _plugins_ready = "plugins" in _cols
        if _uid_ready and _plugins_ready:
            c.execute(_any_sql("chat_config_upsert_uid"),
                      (sid, user_id, "", runtime_id, engine_uid or "", skill, skill_id, _plugins_json))
        elif _uid_ready:
            c.execute(_any_sql("chat_config_upsert_uid_legacy"),
                      (sid, user_id, "", runtime_id, engine_uid or "", skill, skill_id))
        elif _plugins_ready:
            c.execute(_any_sql("chat_config_upsert_plugins"),
                      (sid, user_id, "", runtime_id, skill, skill_id, _plugins_json))
        else:
            c.execute(_any_sql("chat_config_upsert"),
                      (sid, user_id, "", runtime_id, skill, skill_id))


def join_feishu_chat(chat_id: str, conv_id: str, user_id) -> bool:
    with _any_tx() as c:
        c.execute(_any_sql("conversation_owner"), (conv_id,))
        row = c.fetchone()
        if not row or str(row[0]) != str(user_id):
            return False
        c.execute(_any_sql("conversation_clear_im_channel"), (chat_id, conv_id))
        c.execute(_any_sql("conversation_set_im_channel"), (chat_id, conv_id))
    return True


_CONV_WRITABLE = {"title", "status", "runtime_session_id", "agent_session_id",
                  "user_gitcode_token", "conv_type", "issue_number", "im_channel_id"}


def update_conversation_fields(conv_id: str, fields: dict) -> int:
    data = {k: v for k, v in (fields or {}).items() if k in _CONV_WRITABLE}
    if not data:
        return 0
    sets = ", ".join(f"{k}=?" for k in data)
    params = list(data.values()) + [conv_id]
    with _any_cursor(write=True) as c:
        cur = c.execute(
            f"UPDATE chat_conversations SET {sets}, updated_at=datetime('now') WHERE id=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)


def append_chat_message(conversation_id: str, role: str, content: str, task_id: str = "",
                        generate_status=None, plugins=None, structured_result=None) -> int:
    """追加一条会话消息，返回自增主键（task_id 为空走三列插入，与原实现分支一致）。"""
    _plugins_json = json.dumps(list(plugins or []), ensure_ascii=False)
    if structured_result is None:
        _structured_json = ""
    elif isinstance(structured_result, str):
        _structured_json = structured_result
    else:
        _structured_json = json.dumps(structured_result, ensure_ascii=False)
    with _any_cursor(write=True) as c:
        if task_id:
            cur = c.execute(_any_sql("message_insert_with_task"),
                            (conversation_id, role, content, task_id, generate_status,
                             _plugins_json, _structured_json))
        else:
            cur = c.execute(_any_sql("message_insert"),
                            (conversation_id, role, content, _plugins_json, _structured_json))
        return int(getattr(cur, "lastrowid", 0) or 0)


def mark_issue_processing(conv_id: str, user_id, repo_key: str, issue_number) -> None:
    with _any_tx() as c:
        cur = c.execute(_any_sql("issue_processing_by_conversation"), (conv_id, user_id))
        if not getattr(cur, "rowcount", 0):
            c.execute(_any_sql("issue_processing_by_number"), (repo_key, issue_number, user_id))


def upsert_repo_im_binding(chat_id: str, repo_key: str, source: str, bind_by: str,
                           app_id: str) -> int:
    return exec_any("repo_im_binding_upsert",
                    (chat_id, repo_key, source, str(bind_by), app_id))



CHAT_AGENT_SESSION_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS chat_agent_session (
        id TEXT PRIMARY KEY,
        user_id TEXT DEFAULT '',
        repo_key TEXT DEFAULT '',
        source TEXT, repository TEXT, status TEXT,
        runtime TEXT DEFAULT 'opencode',
        skill TEXT DEFAULT '',
        event_history MEDIUMTEXT DEFAULT '[]',
        created_at TEXT, last_active_at TEXT,
        plugins TEXT DEFAULT ''
    )
"""

REPO_IM_GROUP_BINDING_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS repo_im_group_binding (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    im_provider TEXT DEFAULT 'feishu',
    im_chat_id TEXT NOT NULL,
    im_channel_name TEXT DEFAULT '',
    repo_key TEXT NOT NULL,
    bind_by TEXT DEFAULT '',
    im_app_id TEXT DEFAULT '',
    source TEXT DEFAULT '',
    auto_impl_enabled INTEGER DEFAULT 0,
    notify_enabled INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE (im_provider, im_chat_id, im_app_id)
)
"""

_CHAT_SESSION_LEGACY_COLUMNS = (
    ("skill_id", "INTEGER DEFAULT 0"),
    ("skill", "TEXT DEFAULT ''"),
    ("user_id", "INTEGER DEFAULT 0"),
    ("runtime_session_id", "TEXT DEFAULT ''"),
    ("engine_uid", "VARCHAR(36) DEFAULT NULL"),
    ("plugins", "TEXT DEFAULT ''"),
)
_REPO_IM_LEGACY_COLUMNS = (
    ("auto_impl_enabled", "INTEGER DEFAULT 0"),
    ("notify_enabled", "INTEGER DEFAULT 0"),
    ("im_app_id", "TEXT DEFAULT ''"),
    ("im_provider", "TEXT DEFAULT 'feishu'"),
    ("im_channel_name", "TEXT DEFAULT ''"),
    ("source", "TEXT DEFAULT ''"),
)


def chat_session_ddl() -> str:
    return CHAT_AGENT_SESSION_TABLE_SQL


def repo_im_binding_ddl() -> str:
    return REPO_IM_GROUP_BINDING_TABLE_SQL


def _add_legacy_columns(conn: Any, table: str, columns: tuple) -> None:
    for name, decl in columns:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        except Exception as exc:
            log.debug(f"legacy column {table}.{name} skipped: {exc}")


def ensure_chat_session_schema(conn: Any) -> None:
    if conn is None:
        raise ValueError("ensure_chat_session_schema 需要调用方连接（本地库引导）")
    try:
        old = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "sessions" in old and "chat_agent_session" not in old:
            conn.execute("ALTER TABLE sessions RENAME TO chat_agent_session")
            conn.commit()
            log.info("Migrated table sessions -> chat_agent_session")
        elif "sessions" in old and "chat_agent_session" in old:
            conn.execute(
                "INSERT OR IGNORE INTO chat_agent_session (id, repo_key, source, repository, "
                "status, event_history, oc_session_id, created_at, last_active_at) "
                "SELECT id, repo_key, source, repository, status, event_history, oc_session_id, "
                "created_at, last_active_at FROM sessions")
            conn.execute("DROP TABLE sessions")
            conn.commit()
            log.info("Migrated sessions rows into chat_agent_session and dropped legacy table")
    except Exception as exc:
        log.warning(f"Migrate sessions table failed: {exc}")
    conn.execute(CHAT_AGENT_SESSION_TABLE_SQL)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(chat_agent_session)").fetchall()]
        if "runtime_session_id" not in cols:
            conn.execute(
                "ALTER TABLE chat_agent_session ADD COLUMN runtime_session_id TEXT DEFAULT ''")
        if "runtime_id" not in cols:
            conn.execute("ALTER TABLE chat_agent_session ADD COLUMN runtime_id INTEGER DEFAULT 0")
        if "backend" not in cols and "runtime" not in cols:
            conn.execute(
                "ALTER TABLE chat_agent_session ADD COLUMN runtime TEXT DEFAULT 'opencode'")
    except Exception as exc:
        log.warning(f"condition-check chat_agent_session columns failed: {exc}")
    _add_legacy_columns(conn, "chat_agent_session", _CHAT_SESSION_LEGACY_COLUMNS)
    try:
        conn.commit()
    except Exception as exc:
        log.warning(f"commit chat_agent_session schema failed: {exc}")


def ensure_distributed_locks_schema(conn: Any) -> str:
    """在调用方本地库上确保 `distributed_locks` / `branch_guard_state` 在位（worker 启动自检入口）。

    Issue #7196 / #8022：worker 独立进程不跑域迁移，存量库盖章后老轨也不再建这些表 ——
    守卫抢锁/读写状态时 `no such table` 后只能 fail-closed。conn 必填（DDL 必须落在调用方
    所在的库），ensure/verify 实现与 DDL 各只有一份（`distributed_locks_schema` / `schema_ddl`）。
    """
    if conn is None:
        raise ValueError("ensure_distributed_locks_schema 需要调用方连接（本地库引导）")
    from src.domains.runtime.distributed_locks_schema import ensure_distributed_locks
    return ensure_distributed_locks(conn)


def distributed_locks_repair_hint() -> str:
    """distributed_locks / branch_guard_state 缺失时的修复指引（Issue #7196 / #8022）。"""
    from src.domains.runtime.distributed_locks_schema import REPAIR_HINT
    return REPAIR_HINT


def ensure_repo_im_binding_schema(conn: Any) -> None:
    if conn is None:
        raise ValueError("ensure_repo_im_binding_schema 需要调用方连接（本地库引导）")
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "feishu_bindings" in tables and "repo_im_group_binding" not in tables:
            conn.execute("ALTER TABLE feishu_bindings RENAME TO repo_im_group_binding")
            conn.commit()
            log.info("Migrated table feishu_bindings -> repo_im_group_binding")
    except Exception as exc:
        log.warning(f"Migrate feishu_bindings table failed: {exc}")
    conn.execute(REPO_IM_GROUP_BINDING_TABLE_SQL)
    _add_legacy_columns(conn, "repo_im_group_binding", _REPO_IM_LEGACY_COLUMNS)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "feishu_users" in tables:
            conn.execute("DROP TABLE feishu_users")
            conn.commit()
            log.info("Dropped legacy table feishu_users")
    except Exception as exc:
        log.warning(f"Drop feishu_users table failed: {exc}")
    try:
        conn.commit()
    except Exception as exc:
        log.warning(f"commit repo_im_group_binding schema failed: {exc}")



_ORG_BACKFILL_TABLES = ("events", "agent_tasks", "devops_agent_session", "issue")


try:
    from src.domains.runtime.vcs.clone_endpoint import CloneEndpointError
except Exception:
    class CloneEndpointError(RuntimeError):
        pass


def clone_params(repo_key: str, token: str = "") -> dict:
    from src.domains.runtime.vcs.clone_endpoint import clone_params as _impl

    return _impl(repo_key, token)


def clone_auth(provider: str) -> str:
    from src.domains.runtime.vcs.clone_endpoint import clone_auth as _impl

    return _impl(provider)


def clone_url(repo_key: str) -> str:
    from src.domains.runtime.vcs.clone_endpoint import clone_url as _impl

    return _impl(repo_key)


def bootstrap_clone_command(repo_key: str, *, depth: int = 0, dest: str = ".",
                            url: str = "") -> str:
    from src.domains.runtime.vcs.clone_endpoint import bootstrap_clone_command as _impl

    return _impl(repo_key, depth=depth, dest=dest, url=url)


def username_for_token(provider: str, token: str, repo_key: str = "") -> tuple:
    from src.domains.runtime.vcs.clone_identity import username_for_token as _impl

    return _impl(provider, token, repo_key)


def invalidate_clone_identity(provider: str, token: str = "") -> None:
    from src.domains.runtime.vcs.clone_identity import invalidate as _impl

    _impl(provider, token)


def proxy_clone_url(repo_key: str, base_url: str) -> str:
    from src.domains.runtime.vcs.clone_endpoint import proxy_clone_url as _impl

    return _impl(repo_key, base_url)


def resolve_clone_url(repo_key: str, proxy_base: str = "") -> str:
    from src.domains.runtime.vcs.clone_endpoint import resolve_clone_url as _impl

    return _impl(repo_key, proxy_base)


def clone_auth_header(repo_key: str, token: str) -> str:
    from src.domains.runtime.vcs.clone_endpoint import clone_params as _cp

    p = _cp(repo_key, token)
    scheme = str(p.get("clone_auth") or "x_access_token")
    user = str(p.get("username") or "")
    if not user:
        user = "x-access-token" if scheme == "x_access_token" else (
            "oauth2" if scheme == "oauth2" else "")
    import base64 as _b64

    return "Basic " + _b64.b64encode(f"{user}:{token}".encode()).decode()


def backfill_org_id_by_repo(mapping: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    if not mapping:
        return out
    with _any_tx() as c:
        for tbl in _ORG_BACKFILL_TABLES:
            n = 0
            for rk, org in mapping.items():
                cur = c.execute(
                    f"UPDATE {tbl} SET org_id=? WHERE repo_key=? AND (org_id='' OR org_id IS NULL)",
                    (org, rk))
                n += int(getattr(cur, "rowcount", 0) or 0)
            out[tbl] = n
    return out


def backfill_skill_category_id(category_map: dict) -> int:
    total = 0
    if not category_map:
        return total
    with _any_tx() as c:
        for slug, cid in category_map.items():
            cur = c.execute(
                "UPDATE skill SET category_id=? WHERE sub_scene=? AND category_id=0",
                (int(cid), slug))
            total += int(getattr(cur, "rowcount", 0) or 0)
    return total



def _meta_lease_expired(value: str, cutoff_iso: str) -> bool:
    if not value:
        return True
    ts = value.split("|", 1)[1] if "|" in value else value
    return ts < cutoff_iso


def claim_meta_lease(key: str, holder: str, new_val: str, cutoff_iso: str) -> bool:
    with _any_tx() as c:
        cur = c.execute(
            "UPDATE meta SET value=? WHERE key=? AND substr(value,1,?)=?",
            (new_val, key, len(holder) + 1, holder + "|"))
        if int(getattr(cur, "rowcount", 0) or 0) == 1:
            return True
        c.execute("SELECT value FROM meta WHERE key=?", (key,))
        row = c.fetchone()
        cur_val = (row[0] or "") if row else ""
        if cur_val and not _meta_lease_expired(cur_val, cutoff_iso):
            return False
        cur2 = c.execute("UPDATE meta SET value=? WHERE key=? AND value=?",
                         (new_val, key, cur_val))
        if int(getattr(cur2, "rowcount", 0) or 0) == 1:
            return True
        if not cur_val:
            cur3 = c.execute("INSERT INTO meta (key, value) VALUES (?,?)", (key, new_val))
            return int(getattr(cur3, "rowcount", 0) or 0) == 1
        return False


def task_recheck_row(task_id: str):
    return read_one_any("task_recheck_row", (task_id,))


def event_created_ats_by_types(repo_key: str, issue_id: str, types) -> list[tuple]:
    _types = tuple(types or ())
    if not _types:
        return []
    _ph = ",".join(["?"] * len(_types))
    with _any_cursor() as c:
        c.execute(f"SELECT created_at FROM events WHERE repo_key=? AND issue_id=? "
                  f"AND event_type IN ({_ph})", (repo_key, issue_id, *_types))
        return [tuple(r) for r in (c.fetchall() or [])]


def tasks_result_texts(task_ids, chunk: int = 500) -> dict:
    out: dict = {}
    ids = list(task_ids or [])
    if not ids:
        return out
    with _any_cursor() as c:
        for i in range(0, len(ids), chunk):
            _ids = ids[i:i + chunk]
            _ph = ",".join(["?"] * len(_ids))
            try:
                c.execute(f"SELECT id, result_text FROM agent_tasks WHERE id IN ({_ph})",
                          tuple(_ids))
                for tid, rt in c.fetchall() or []:
                    out[tid] = rt or ""
            except Exception as exc:
                log.warning(f"result_text batch fetch failed (chunk {i // chunk}): {exc}")
    return out


def tasks_completed_page(cutoff: str, last_id: str, chunk: int = 500,
                         last_completed_at: str = "") -> list[tuple]:
    with _any_cursor() as c:
        if cutoff:
            cursor_ts = last_completed_at or cutoff
            c.execute(_any_sql("tasks_completed_page_cutoff"),
                      (cutoff, cursor_ts, cursor_ts, last_id, int(chunk)))
        else:
            c.execute(_any_sql("tasks_completed_page_all"), (last_id, int(chunk)))
        return [tuple(r) for r in (c.fetchall() or [])]



def issue_statuses_by_numbers(repo_key: str, numbers, chunk: int = 500) -> dict:
    out: dict = {}
    nums = [str(n) for n in (numbers or []) if str(n)]
    if not repo_key or not nums:
        return out
    with _any_cursor() as c:
        for i in range(0, len(nums), chunk):
            part = nums[i:i + chunk]
            ph = ",".join(["?"] * len(part))
            c.execute(f"SELECT issue_number, status FROM issue WHERE repo_key=? "
                      f"AND issue_number IN ({ph})", (repo_key, *part))
            for num, status in (c.fetchall() or []):
                out.setdefault(str(num), status or "")
    return out


def task_event_seqs(task_ids, chunk: int = 500) -> dict:
    out: dict = {}
    ids = [str(t) for t in (task_ids or []) if str(t)]
    if not ids:
        return out
    with _any_cursor() as c:
        for i in range(0, len(ids), chunk):
            part = ids[i:i + chunk]
            ph = ",".join(["?"] * len(part))
            c.execute(f"SELECT id, event_seq FROM agent_tasks WHERE id IN ({ph})",
                      tuple(part))
            for tid, seq in (c.fetchall() or []):
                out[str(tid)] = int(seq or 0)
    return out


class BatchRows(dict):

    __slots__ = ("completed_keys",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.completed_keys: set = set()


def a2a_events_by_issues(pairs, chunk: int = 200) -> "BatchRows":
    out = BatchRows()
    grouped: dict = {}
    for pair in (pairs or []):
        try:
            rk, iid = pair
        except Exception:
            continue
        rk, iid = str(rk or ""), str(iid or "")
        if rk and iid:
            grouped.setdefault(rk, [])
            if iid not in grouped[rk]:
                grouped[rk].append(iid)
    if not grouped:
        return out
    with _any_cursor() as c:
        for rk, ids in grouped.items():
            for i in range(0, len(ids), chunk):
                part = ids[i:i + chunk]
                ph = ",".join(["?"] * len(part))
                try:
                    c.execute("SELECT issue_id, created_at, agent_type, status, payload "
                              "FROM events WHERE repo_key=? AND event_type='a2a_event' "
                              f"AND issue_id IN ({ph})", (rk, *part))
                    for iid, created, agent, status, payload in (c.fetchall() or []):
                        out.setdefault((rk, str(iid or "")), []).append(
                            (created, agent, status, payload))
                except Exception as exc:
                    log.warning(f"a2a evidence batch fetch failed (repo={rk}): {exc}")
                else:
                    out.completed_keys.update((rk, str(_iid or "")) for _iid in part)
    return out


def issue_card_batch(repo_key: str, numbers, chunk: int = 500) -> dict:
    out: dict = {}
    nums = [str(n) for n in (numbers or []) if str(n)]
    if not repo_key or not nums:
        return out
    with _any_cursor() as c:
        for i in range(0, len(nums), chunk):
            part = nums[i:i + chunk]
            ph = ",".join(["?"] * len(part))
            c.execute(f"SELECT issue_number, stage, parent_issue_id, is_subtask_mode "
                      f"FROM issue WHERE repo_key=? AND issue_number IN ({ph})",
                      (repo_key, *part))
            for num, stage, parent, sub in (c.fetchall() or []):
                out.setdefault(str(num), (stage or "", parent or "", sub or 0))
    return out


def tasks_created_at_by_repos(repo_keys, after_iso: str, after_space: str) -> dict:
    out: dict = {}
    keys = [str(r) for r in (repo_keys or []) if str(r)]
    if not keys:
        return out
    with _any_cursor() as c:
        for i in range(0, len(keys), 500):
            part = keys[i:i + 500]
            ph = ",".join(["?"] * len(part))
            c.execute("SELECT repo_key, issue_id, agent_type, created_at FROM agent_tasks "
                      f"WHERE repo_key IN ({ph}) AND (created_at > ? OR created_at > ?)",
                      (*part, after_iso, after_space))
            for rk, iid, agent, created in (c.fetchall() or []):
                out.setdefault((str(rk or ""), str(iid or ""), str(agent or "")),
                               []).append(created)
    return out



def _dash_where(repo_keys=None, org_id=None, prefix: str = "WHERE 1=1") -> tuple[str, list]:
    parts = [prefix]
    params: list = []
    keys = [str(k) for k in (repo_keys or []) if k]
    if keys:
        parts.append(f"AND repo_key IN ({','.join(['?'] * len(keys))})")
        params += keys
    if org_id:
        parts.append("AND org_id=?")
        params.append(org_id)
    return " ".join(parts), params


def dashboard_task_status_counts(repo_keys=None, org_id=None) -> list[tuple]:
    where, params = _dash_where(repo_keys, org_id)
    with _any_cursor() as c:
        c.execute(f"SELECT status, COUNT(*) FROM agent_tasks {where} GROUP BY status", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_issue_latest_status_counts(repo_keys=None, org_id=None) -> list[tuple]:
    where, params = _dash_where(repo_keys, org_id,
                                prefix="WHERE issue_id IS NOT NULL AND issue_id <> ''")
    with _any_cursor() as c:
        c.execute(
            "SELECT t.status, COUNT(*) FROM ("
            "SELECT issue_id, MAX(id) AS max_id FROM agent_tasks "
            f"{where} GROUP BY issue_id"
            ") latest JOIN agent_tasks t ON t.id = latest.max_id GROUP BY t.status", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def _normalized_utc(raw):
    from datetime import datetime, timezone
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    from src.kernel.time_utils import normalize_event_time
    s = normalize_event_time(raw)
    if not s or not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _last_progress_map(message_rows) -> dict:
    out: dict = {}
    for task_id, created_at in message_rows or []:
        ts = _normalized_utc(created_at)
        if ts is None:
            continue
        key = str(task_id)
        prev = out.get(key)
        if prev is None or ts > prev:
            out[key] = ts
    return out


def _task_stuck_dual_bound(started_at, last_msg_at,
                           stuck_cutoff, progress_cutoff) -> bool:
    started = _normalized_utc(started_at)
    cut_stuck = _normalized_utc(stuck_cutoff)
    cut_prog = _normalized_utc(progress_cutoff)
    if started is None or cut_stuck is None or cut_prog is None:
        return False
    if not started < cut_stuck:
        return False
    last_progress = _normalized_utc(last_msg_at) or started
    return last_progress < cut_prog


def dashboard_stuck_tasks(cutoff_iso: str, repo_keys=None, org_id=None,
                          limit: int = 100, progress_cutoff: str = "") -> list[tuple]:
    if not progress_cutoff:
        progress_cutoff = cutoff_iso
    where, params = _dash_where(repo_keys, org_id,
                                prefix="WHERE t.status='running' AND t.started_at IS NOT NULL "
                                       "AND t.started_at != ''")
    with _any_cursor() as c:
        c.execute(
            "SELECT t.id, t.agent_type, t.runtime_id, t.started_at, t.repo_key, t.issue_id, "
            f"t.event_seq FROM agent_tasks t {where} ORDER BY t.started_at ASC", params)
        rows = [tuple(r) for r in (c.fetchall() or [])]
        c.execute(
            "SELECT m.task_id, m.created_at FROM task_messages m "
            "JOIN agent_tasks t ON t.id = m.task_id "
            f"{where}", params)
        progress = _last_progress_map(c.fetchall() or [])
    out: list[tuple] = []
    for r in rows:
        if _task_stuck_dual_bound(r[3], progress.get(str(r[0])), cutoff_iso, progress_cutoff):
            out.append(r)
        if len(out) >= int(limit):
            break
    return out


def dashboard_failed_tasks(repo_keys=None, org_id=None) -> list[tuple]:
    where, params = _dash_where(repo_keys, org_id,
                                prefix="WHERE status IN ('failed','blocked')")
    with _any_cursor() as c:
        c.execute(
            "SELECT id, agent_type, runtime_id, started_at, completed_at, repo_key, issue_id, "
            "event_seq, result_text, exit_code, errors, "
            "(SELECT e.failure_info FROM events e WHERE e.seq = agent_tasks.event_seq) AS failure_info "
            f"FROM agent_tasks {where} ORDER BY completed_at DESC", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_task_by_source(repo_keys=None, org_id=None) -> list[tuple]:
    where, params = _dash_where(repo_keys, org_id,
                                prefix="WHERE status IN ('queued','dispatched','running')")
    with _any_cursor() as c:
        c.execute(f"SELECT agent_type, status, COUNT(*) FROM agent_tasks {where} "
                  "GROUP BY agent_type, status", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_today_status_counts(day_prefix: str, repo_keys=None, org_id=None) -> list[tuple]:
    where, params = _dash_where(repo_keys, org_id, prefix="WHERE created_at LIKE ?")
    with _any_cursor() as c:
        c.execute(f"SELECT status, COUNT(*) FROM agent_tasks {where} GROUP BY status",
                  [day_prefix + "%"] + params)
        return [tuple(r) for r in (c.fetchall() or [])]


_DASH_WORKER_COLS = (
    "SELECT id, name, device_name, status, last_seen_at, last_ip, cpu_percent, memory_percent, "
    "disk_percent, tmp_percent, bandwidth_percent, bandwidth_mbps, load_avg, owner_name, spec "
    "FROM runtime_credentials WHERE status != 'revoked' "
    "AND last_seen_at IS NOT NULL AND last_seen_at >= ?")


def _personal_visibility_clause(uname: str, repo: str = "", *, scope_col: str,
                                owner_col: str, repo_col: str,
                                local_col: str = "") -> tuple[str, list]:
    parts = []
    params: list = []
    if local_col:
        parts.append(f"COALESCE({local_col}, 0)=0")
    parts.append(f"{scope_col}='global'")
    parts.append(f"({scope_col}='user' AND {owner_col}=?)")
    params.append(uname)
    if repo:
        from src.kernel.repo_key import repo_key_candidates
        base = repo.split(":", 1)[1] if ":" in repo else repo
        cands = repo_key_candidates(base)
        ph = ",".join("?" * len(cands))
        parts.append(f"{repo_col} IN ({ph})")
        params.extend(cands)
    return " OR ".join(parts), params


def dashboard_worker_rows(stale_cutoff: str, org_id=None, uname: str = "",
                          repo_key: str = "", repo: str = "") -> list[tuple]:
    with _any_cursor() as c:
        if org_id:
            c.execute(_DASH_WORKER_COLS + " AND org_id=? ORDER BY id", (stale_cutoff, org_id))
        else:
            clause, vis_params = _personal_visibility_clause(
                uname, repo, scope_col="scope", owner_col="owner_name", repo_col="repo_key")
            c.execute(_DASH_WORKER_COLS + f" AND ({clause}) ORDER BY id",
                      [stale_cutoff, *vis_params])
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_local_runtimes(org_id=None) -> list[tuple]:
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if disable_recognize_local_engine():
        return []
    sql = ("SELECT ar.id, ar.name, ar.status, ar.last_seen_at, ar.host_name, "
           "ar.healthy, ar.busy_slots, ar.max_concurrent FROM agent_runtimes ar "
           "WHERE ar.credential_id = 0")
    params: list = []
    if org_id:
        sql += " AND ar.org_id=?"
        params.append(org_id)
    with _any_cursor() as c:
        c.execute(sql, params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_running_counts(org_id=None, repo_keys=None) -> list[tuple]:
    where, params = _dash_where(repo_keys, org_id, prefix="WHERE status='running'")
    with _any_cursor() as c:
        c.execute(f"SELECT runtime_id, COUNT(*) FROM agent_tasks {where} GROUP BY runtime_id", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_avg_durations(org_id=None, repo_keys=None) -> list[tuple]:
    where, params = _dash_where(
        repo_keys, org_id,
        prefix="WHERE status IN ('completed','failed') AND runtime_id > 0")
    with _any_cursor() as c:
        try:
            c.execute(
                "SELECT runtime_id, AVG(CASE WHEN completed_at IS NOT NULL AND started_at IS NOT NULL "
                "THEN (strftime('%s', completed_at) - strftime('%s', started_at)) ELSE NULL END) "
                f"AS avg_sec FROM agent_tasks {where} GROUP BY runtime_id", params)
            return [tuple(r) for r in (c.fetchall() or [])]
        except Exception:
            c.execute(
                "SELECT runtime_id, AVG(TIMESTAMPDIFF(SECOND, started_at, completed_at)) AS avg_sec "
                f"FROM agent_tasks {where} AND started_at IS NOT NULL AND completed_at IS NOT NULL "
                "GROUP BY runtime_id", params)
            return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_runtime_rows(org_id=None, uname=None, repo="", repo_keys=None) -> list[tuple]:
    sql = ("SELECT ar.id, ar.name, ar.credential_id, ar.status, ar.last_seen_at, ar.provider, "
           "ar.healthy, ar.busy_slots, ar.max_concurrent, ar.version, rc.name AS rc_name, "
           "rc.device_name, rc.status AS cred_status, rc.id AS cred_pk, ar.host_name, "
           "ar.probe_status, ar.probe_latency, ar.probe_last, ar.probe_error, ar.org_id, "
           "ar.installed, ar.probe_reason "
           "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON ar.credential_id = rc.id")
    conds: list = []
    params: list = []
    if org_id:
        conds.append("ar.org_id=?")
        params.append(org_id)
    elif uname is not None:
        clause, vis_params = _personal_visibility_clause(
            uname, repo, scope_col="rc.scope", owner_col="rc.owner_name",
            repo_col="rc.repo_key", local_col="ar.credential_id")
        conds.append(f"({clause})")
        params.extend(vis_params)
    keys = [str(k) for k in (repo_keys or []) if k]
    if keys and not org_id:
        ph = ",".join("?" * len(keys))
        conds.append(f"(COALESCE(ar.credential_id, 0)=0 OR rc.repo_key IN ({ph}) OR ar.repo_key IN ({ph}))")
        params.extend(keys)
        params.extend(keys)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY ar.id"
    with _any_cursor() as c:
        c.execute(sql, params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_credential_scope_owner(cred_id) -> tuple | None:
    return read_one_any("runtime_credentials_scope_owner", (cred_id,))


def dashboard_credential_name_device(cred_id) -> tuple | None:
    return read_one_any("runtime_credentials_name_device", (cred_id,))


def dashboard_issue_contrib(repo_keys) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT COALESCE(NULLIF(created_by,''), '') AS creator, "
            "COALESCE(assignee,'') AS assignee, COALESCE(user_id,0), COUNT(*), "
            f"SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) FROM issue "
            f"WHERE repo_key IN ({ph}) AND is_subtask_mode=0 "
            "GROUP BY creator, assignee, COALESCE(user_id,0)", keys)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_task_issue_rows(task_ids, chunk: int = 500) -> list[tuple]:
    """token 归属链回链：[(task_id, created_by, assignee, user_id, is_subtask_mode, issue_id)]。

    agent_tasks ⋈ issue（都在本域），分块避免 SQLite 变量上限。

    Issue #6084 B：改两步探测（先按 id 取任务轻量行，再按 (repo_key,
    issue_number) 批量探测 issue 唯一索引），消除 SQL 里 CAST(SUBSTR(...))
    跨类型换算 join（原写法 issue_number 整型 × issue_id "#123" 字符串无法
    命中两侧索引，agent_tasks 侧 type=ALL + Using temporary）。列序与原查询
    逐字一致（调用方按下标解包）：孤儿任务 issue 侧列全 NULL、user_id 列
    COALESCE(...,0) 保持 0 口径；只读统计路径包 _bounded_read_timeout 兜底。
    """
    ids = [t for t in (task_ids or []) if t]
    out: list[tuple] = []
    for i in range(0, len(ids), chunk):
        part = ids[i:i + chunk]
        with _any_cursor() as c:
            with _bounded_read_timeout(c):
                task_rows = _task_issue_rows_by_id(c, part)
            out.extend(_task_issue_attribution_rows(c, task_rows))
    return out



def agent_session_row(repo_keys, agent_type: str, token_field: str) -> tuple | None:
    import re as _re

    if not _re.match(r"^[a-z_]+$", token_field or ""):
        raise ValueError(f"invalid session token field: {token_field!r}")
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return None
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT id, runtime_id, skill, skill_id, " + token_field + ", runtime_session_id, "
            "status, last_active_at, enable, subscribe_events FROM devops_agent_session "
            f"WHERE repo_key IN ({ph}) AND agent_type=?", (*keys, agent_type))
        return c.fetchone()


def event_status_counts(repo_keys, agent_type: str) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT status, COUNT(*) FROM events WHERE repo_key IN ({ph}) "
                  "AND agent_type=? GROUP BY status", (*keys, agent_type))
        return [tuple(r) for r in (c.fetchall() or [])]


_EVENT_SEARCH_COLS = (
    "seq, event_type, title, actor, summary, status, created_at, runtime, "
    "skill, exit_code, duration, started_at, completed_at, issue_id, repo_key")

# Keyword clause/matching helpers live in search_sql (shared with issue search).


def events_search(repo_keys, agent_type: str, keyword: str = "", page: int = 1,
                  page_size: int = 10, timeout_s: float | None = None,
                  max_results: int | None = None) -> tuple[int, list[tuple]]:
    """事件历史搜索（keyword 命中 seq/issue_id/event_type/title/summary/actor）。

    返回 (total, rows)。keyword 在 owner 域构造并受服务端超时/页大小上限约束
    （Issue #7793）：SQLite 命中按命中列过滤的 FTS5 trigram，MySQL 命中对应列的
    FULLTEXT + 精确 LIKE 校验；短关键词或索引不适用的关键词回退 LIKE，同样受
    timeout 与 SEARCH_MAX_RESULTS 上限约束。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return 0, []
    cap = search_max_results() if max_results is None else max(1, int(max_results))
    page_size = max(1, min(int(page_size or 10), cap))
    page = max(1, int(page or 1))

    def _run(_deadline):
        ph = ",".join(["?"] * len(keys))
        where = [f"repo_key IN ({ph})", "agent_type=?"]
        params: list = list(keys) + [agent_type]
        clause = events_search_clause(keyword, params)
        if clause:
            where.append(clause)
        where_sql = " AND ".join(where)
        offset = max(0, (page - 1) * page_size)
        with _any_cursor() as c:
            c.execute(f"SELECT COUNT(*) FROM events WHERE {where_sql}", params)
            total = int((c.fetchone() or [0])[0] or 0)
            c.execute(f"SELECT {_EVENT_SEARCH_COLS} FROM events WHERE {where_sql} "
                      "ORDER BY seq DESC LIMIT ? OFFSET ?",
                      params + [page_size, offset])
            return total, [tuple(r) for r in (c.fetchall() or [])]

    return run_search(_run, label="events_search", timeout_s=timeout_s)


def attach_event_trace_origins(events) -> None:
    from src.domains.runtime.pipeline_status import attach_trace_origins_for
    attach_trace_origins_for(None, None, events, reader=_any_cursor)


def event_seq_page(repo_keys, agent_type: str, seq: int, keyword: str = "",
                   page_size: int = 10, timeout_s: float | None = None) -> "int | None":
    """目标事件在事件历史（seq 倒序）中的页码；不在过滤结果内返回 None。

    与 events_search 使用同一 repo_key/agent_type/keyword 过滤口径，供 Agent
    详情按 seq 深链定位时计算 page（Issue #5394）。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return None
    try:
        seq = int(seq)
        page_size = int(page_size or 10)
    except (TypeError, ValueError):
        return None
    if seq <= 0 or page_size <= 0:
        return None

    def _run(_deadline):
        ph = ",".join(["?"] * len(keys))
        where = [f"repo_key IN ({ph})", "agent_type=?"]
        params: list = list(keys) + [agent_type]
        clause = events_search_clause(keyword, params)
        if clause:
            where.append(clause)
        where_sql = " AND ".join(where)
        with _any_cursor() as c:
            c.execute(f"SELECT 1 FROM events WHERE {where_sql} AND seq=? LIMIT 1",
                      params + [seq])
            if not c.fetchone():
                return None
            c.execute(f"SELECT COUNT(*) FROM events WHERE {where_sql} AND seq>?",
                      params + [seq])
            rank = int((c.fetchone() or [0])[0] or 0)
        return rank // page_size + 1

    return run_search(_run, label="event_seq_page", timeout_s=timeout_s)


def events_search_global(keyword: str, timeout_s: float | None = None,
                         max_results: int | None = None) -> list[tuple]:
    """全局事件搜索候选行（5 列：seq, repo_key, event_type, title, status）。

    `keyword` 命中 title / event_type / repo_key，seq 倒序取**前 10 行**
    （SEARCH_MAX_RESULTS 可进一步压低上限）。SQLite 走按命中列过滤的 FTS5，
    MySQL 走对应列 FULLTEXT + 精确 LIKE；短关键词或索引不适用的关键词回退 LIKE。
    不按仓库过滤 —— 可见仓库过滤与权限判定留在调用方，库层 LIMIT 先于过滤生效。
    """
    limit = global_event_limit(max_results)

    def _run(_deadline):
        name, params = global_event_query(keyword, limit)
        rows = read_all_any(name, params)
        return [tuple(r) for r in rows][:limit]

    return run_search(_run, label="events_search_global", timeout_s=timeout_s)


def agent_types_search_global(keyword: str, timeout_s: float | None = None,
                              max_results: int | None = None) -> list[tuple]:
    """全局智能体类型搜索（3 列：agent_type, display_name, icon）。

    `keyword` 命中 agent_type / display_name（两侧 LOWER，`%…%` 在本域拼）。
    不过滤 `enable`、不排序；Issue #7793 起受服务端超时与 SEARCH_MAX_RESULTS
    结果上限约束。
    """
    cap = search_max_results() if max_results is None else max(1, int(max_results))

    def _run(_deadline):
        kw = f"%{str(keyword or '').lower()}%"
        rows = read_all_any("agent_type_search_global", (kw, kw, cap))
        return [tuple(r) for r in rows][:cap]

    return run_search(_run, label="agent_types_search_global", timeout_s=timeout_s)


def vod_conversations_delete(agent_session_ids=None) -> int:
    ids = [str(i) for i in (agent_session_ids or []) if i]
    if not ids:
        return 0
    ph = ",".join(["?"] * len(ids))
    with _any_cursor(write=True) as c:
        cur = c.execute(f"DELETE FROM vod_conversations WHERE agent_session_id IN ({ph})", ids)
        return int(getattr(cur, "rowcount", 0) or 0)


def vod_conversations_delete_by_repo(repo_key: str) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "DELETE FROM vod_conversations WHERE agent_session_id IN "
            "(SELECT id FROM devops_agent_session WHERE repo_key=? AND agent_type='vod')",
            (repo_key,))
        return int(getattr(cur, "rowcount", 0) or 0)


def skill_id_by_name_scope(name: str, scope: str, owners=None) -> int:
    if not name or not scope:
        return 0
    _owners = [str(o) for o in (owners or []) if o]
    with _any_cursor() as c:
        if _owners:
            ph = ",".join(["?"] * len(_owners))
            c.execute(f"SELECT id FROM skill WHERE skill_name=? AND scope=? "
                      f"AND owner_id IN ({ph}) AND is_active=1 LIMIT 1",
                      (name, scope, *_owners))
        else:
            c.execute("SELECT id FROM skill WHERE skill_name=? AND scope=? AND is_active=1 LIMIT 1",
                      (name, scope))
        row = c.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def scene_detach_log_rebound(scene_row_id, node_tag: str, rebound_at: str) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE scene_engine_detach_log SET rebound_at=? WHERE scene_row_id=? AND node_tag=? "
            "AND (rebound_at='' OR rebound_at IS NULL)", (rebound_at, scene_row_id, node_tag))
        return int(getattr(cur, "rowcount", 0) or 0)



_SKILL_LIST_COLS = (
    "id, skill_name, display_name, description, agent_type, scope, owner_id, "
    "is_featured, like_count, sub_scene, category_id, cat_l1_id, cat_l2_id, tags, summary")


def _skill_scope_conditions(scope=None, user_id="", repo_key="", org_id="") -> tuple[list, list]:
    conds: list = ["is_active=1"]
    params: list = []
    if scope == "all":
        pass
    elif scope == "official":
        conds.append("scope='official'")
    elif scope == "repo":
        conds.append("scope='repo'")
        conds.append("owner_id=?")
        params.append(repo_key)
    elif scope == "user":
        conds.append("scope='user'")
        conds.append("owner_id=?")
        params.append(str(user_id))
    elif repo_key:
        conds.append("(scope='official' OR (scope='user' AND owner_id=?) "
                     "OR (scope='repo' AND owner_id=?))")
        params.extend([str(user_id), repo_key])
    else:
        conds.append("(scope='official' OR (scope='user' AND owner_id=?))")
        params.append(str(user_id))
    if org_id and scope not in ("repo", "user"):
        conds.append("(COALESCE(org_id,'') IN ('', '0') OR org_id=?)")
        params.append(org_id)
    return conds, params


def skill_search(scope=None, user_id="", repo_key="", org_id="", q: str = "",
                 agent_type: str = "", category_id: int = 0, sort: str = "",
                 page: int = 1, page_size: int = 0, cat_l1_id: int = 0,
                 cat_l2_id: int = 0) -> tuple[int, list[tuple]]:
    conds, params = _skill_scope_conditions(scope, user_id, repo_key, org_id)
    kw = (q or "").strip()
    if kw:
        like = f"%{kw}%"
        conds.append("(skill_name LIKE ? OR display_name LIKE ? OR description LIKE ?)")
        params.extend([like, like, like])
    at = (agent_type or "").strip()
    if at:
        conds.append("agent_type=?")
        params.append(at)
    if category_id and int(category_id) > 0:
        conds.append("category_id=?")
        params.append(int(category_id))
    if cat_l1_id and int(cat_l1_id) > 0:
        conds.append("cat_l1_id=?")
        params.append(int(cat_l1_id))
    if cat_l2_id and int(cat_l2_id) > 0:
        conds.append("cat_l2_id=?")
        params.append(int(cat_l2_id))

    where_sql = " WHERE " + " AND ".join(conds)
    order_by = ("ORDER BY updated_at DESC" if sort == "latest"
                else "ORDER BY like_count DESC" if sort == "hot"
                else "ORDER BY agent_type, skill_name")
    with _any_cursor() as c:
        if page_size and int(page_size) > 0:
            c.execute(f"SELECT COUNT(*) FROM skill{where_sql}", params)
            total = int((c.fetchone() or [0])[0] or 0)
            offset = max(0, (int(page) - 1) * int(page_size))
            c.execute(f"SELECT {_SKILL_LIST_COLS} FROM skill{where_sql} {order_by} "
                      f"LIMIT {int(page_size)} OFFSET {offset}", params)
            return total, [tuple(r) for r in (c.fetchall() or [])]
        c.execute(f"SELECT {_SKILL_LIST_COLS} FROM skill{where_sql} {order_by}", params)
        return 0, [tuple(r) for r in (c.fetchall() or [])]


def skill_created_by_map(skill_ids) -> dict[int, str]:
    ids = [int(i) for i in (skill_ids or [])]
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    with _any_cursor() as c:
        c.execute(f"SELECT id, created_by FROM skill WHERE is_active=1 AND id IN ({placeholders})",
                  ids)
        return {int(r[0]): (r[1] or "") for r in (c.fetchall() or [])}


def skill_agent_counts(scope=None, user_id="", repo_key="", org_id="") -> list[tuple]:
    conds, params = _skill_scope_conditions(scope, user_id, repo_key, org_id)
    where_sql = " WHERE " + " AND ".join(conds)
    with _any_cursor() as c:
        c.execute(
            f"SELECT agent_type, COUNT(*) FROM skill{where_sql} GROUP BY agent_type ORDER BY "
            "CASE agent_type WHEN 'vod' THEN 1 WHEN 'issue' THEN 2 WHEN 'coding' THEN 3 "
            "WHEN 'qa' THEN 4 WHEN 'sre' THEN 5 WHEN 'chat' THEN 6 ELSE 99 END", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def skill_download_row(skill_id, user_id="", repo_key: str = "") -> tuple | None:
    with _any_cursor() as c:
        if repo_key:
            c.execute(
                "SELECT id, skill_path, scope, owner_id, skill_name FROM skill WHERE id=? "
                "AND is_active=1 AND (scope='official' OR (scope='user' AND owner_id=?) "
                "OR (scope='repo' AND owner_id=?))",
                (int(skill_id), str(user_id), repo_key))
        else:
            c.execute(
                "SELECT id, skill_path, scope, owner_id, skill_name FROM skill WHERE id=? "
                "AND is_active=1 AND (scope='official' OR (scope='user' AND owner_id=?) "
                "OR scope='repo')", (int(skill_id), str(user_id)))
        return c.fetchone()


def skill_repo_id_by_name(name: str, owner_id: str) -> int:
    with _any_cursor() as c:
        c.execute("SELECT id FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? "
                  "AND is_active=1 LIMIT 1", (name, owner_id))
        row = c.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def skill_repo_count_by_name(name: str, owner_id: str) -> int:
    with _any_cursor() as c:
        c.execute("SELECT COUNT(*) FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? "
                  "AND is_active=1", (name, owner_id))
        return int((c.fetchone() or [0])[0] or 0)


def skill_delete_by_id(skill_id) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("DELETE FROM skill WHERE id=?", (int(skill_id),))
        return int(getattr(cur, "rowcount", 0) or 0)


def skill_exists_active(skill_id) -> bool:
    return read_one_any("skill_exists_active", (int(skill_id),)) is not None



REPO_KEY_TABLES = (
    "issue", "issue_state", "issue_agent_session", "events", "event_skipped",
    "event_thread", "agent_tasks", "chat_conversations", "chat_agent_session",
    "devops_agent_session", "repo_im_group_binding",
)


def _rt_existing_tables(c) -> set:
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except Exception:
        try:
            return {list(r)[-1] for r in c.execute("SHOW TABLES")}
        except Exception:
            return set()


def _rt_has_repo_key(c, table: str) -> bool:
    try:
        return "repo_key" in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    except Exception:
        return False


def _rt_unique_repo_key(c, table: str) -> bool:
    try:
        for ci in c.execute(f"PRAGMA table_info({table})"):
            if ci[5] == 1 and ci[1] == "repo_key":
                return True
        for idx in c.execute(f"PRAGMA index_list({table})"):
            if idx[2] == 1:
                cols = [x[2] for x in c.execute(f"PRAGMA index_info({idx[1]})")]
                if cols and cols[0] == "repo_key":
                    return True
    except Exception as exc:
        log.debug(f"unique-repo-key probe skipped for {table}: {exc}")
    return False


def migrate_repo_key_runtime(old_keys, new: str) -> dict[str, int]:
    keys = [str(k) for k in (old_keys or []) if k]
    out: dict[str, int] = {}
    if not keys:
        return out
    ph = ",".join(["?"] * len(keys))
    with _any_tx() as c:
        existing = _rt_existing_tables(c)
        for tbl in REPO_KEY_TABLES:
            if tbl not in existing or not _rt_has_repo_key(c, tbl):
                continue
            n = 0
            if _rt_unique_repo_key(c, tbl):
                c.execute(f"SELECT repo_key FROM {tbl} WHERE repo_key IN ({ph})", keys)
                for (rk,) in (c.fetchall() or []):
                    if c.execute(f"SELECT 1 FROM {tbl} WHERE repo_key=? LIMIT 1", (new,)).fetchone():
                        cur = c.execute(f"DELETE FROM {tbl} WHERE repo_key=?", (rk,))
                    else:
                        cur = c.execute(f"UPDATE {tbl} SET repo_key=? WHERE repo_key=?", (new, rk))
                    n += int(getattr(cur, "rowcount", 0) or 0)
            else:
                cur = c.execute(f"UPDATE {tbl} SET repo_key=? WHERE repo_key IN ({ph})",
                                [new] + keys)
                n = int(getattr(cur, "rowcount", 0) or 0)
            if n:
                out[tbl] = n

        if "skill" in existing:
            n = 0
            c.execute(f"SELECT id, skill_name FROM skill WHERE scope='repo' AND owner_id IN ({ph})",
                      keys)
            for sid, skill_name in (c.fetchall() or []):
                conflict = c.execute(
                    "SELECT 1 FROM skill WHERE scope='repo' AND owner_id=? AND skill_name=? LIMIT 1",
                    (new, skill_name)).fetchone()
                if conflict:
                    cur = c.execute("DELETE FROM skill WHERE id=?", (sid,))
                else:
                    cur = c.execute("UPDATE skill SET owner_id=? WHERE id=?", (new, sid))
                n += int(getattr(cur, "rowcount", 0) or 0)
            if n:
                out["skill"] = n

        if "meta" in existing:
            n = 0
            for prefix in ("onboarded:", "cleanup_pending:"):
                for old in keys:
                    old_k, new_k = f"{prefix}{old}", f"{prefix}{new}"
                    if c.execute("SELECT 1 FROM meta WHERE `key`=? LIMIT 1", (new_k,)).fetchone():
                        cur = c.execute("DELETE FROM meta WHERE `key`=?", (old_k,))
                    else:
                        cur = c.execute("UPDATE meta SET `key`=? WHERE `key`=?", (new_k, old_k))
                    n += int(getattr(cur, "rowcount", 0) or 0)
            if n:
                out["meta"] = n
    return out



def purge_repo_rows(keys, dry_run: bool = False) -> dict[str, int]:
    _keys = [str(k) for k in (keys or []) if k]
    stats: dict[str, int] = {}
    if not _keys:
        return stats
    ph = ",".join(["?"] * len(_keys))
    with _any_tx() as c:
        existing = _rt_existing_tables(c)
        if dry_run:
            for tbl in REPO_KEY_TABLES:
                if tbl in existing:
                    c.execute(f"SELECT COUNT(*) FROM {tbl} WHERE repo_key IN ({ph})", _keys)
                    stats[tbl] = int((c.fetchone() or [0])[0] or 0)
            return stats

        if "agent_tasks" in existing and "task_messages" in existing:
            c.execute(f"SELECT id FROM agent_tasks WHERE repo_key IN ({ph})", _keys)
            ids = [r[0] for r in (c.fetchall() or [])]
            if ids:
                _p = ",".join(["?"] * len(ids))
                cur = c.execute(f"DELETE FROM task_messages WHERE task_id IN ({_p})", ids)
                stats["task_messages"] = int(getattr(cur, "rowcount", 0) or 0)
        if "devops_agent_session" in existing and "vod_conversations" in existing:
            cur = c.execute(
                "DELETE FROM vod_conversations WHERE agent_session_id IN "
                f"(SELECT id FROM devops_agent_session WHERE repo_key IN ({ph}))", _keys)
            stats["vod_conversations"] = int(getattr(cur, "rowcount", 0) or 0)
        if "chat_conversations" in existing and "chat_messages" in existing:
            c.execute(f"SELECT id FROM chat_conversations WHERE repo_key IN ({ph})", _keys)
            ids = [r[0] for r in (c.fetchall() or [])]
            if ids:
                _p = ",".join(["?"] * len(ids))
                cur = c.execute(f"DELETE FROM chat_messages WHERE conversation_id IN ({_p})", ids)
                stats["chat_messages"] = int(getattr(cur, "rowcount", 0) or 0)

        for tbl in REPO_KEY_TABLES:
            if tbl not in existing:
                continue
            cur = c.execute(f"DELETE FROM {tbl} WHERE repo_key IN ({ph})", _keys)
            stats[tbl] = int(getattr(cur, "rowcount", 0) or 0)

        if "skill" in existing:
            cur = c.execute(f"DELETE FROM skill WHERE scope='repo' AND owner_id IN ({ph})", _keys)
            stats["skill"] = int(getattr(cur, "rowcount", 0) or 0)

        if "meta" in existing:
            ob_keys = [f"onboarded:{k}" for k in _keys]
            _p = ",".join(["?"] * len(ob_keys))
            cur = c.execute(f"DELETE FROM meta WHERE `key` IN ({_p})", ob_keys)
            stats["meta_onboarded"] = int(getattr(cur, "rowcount", 0) or 0)
    return stats


def meta_set(key: str, value: str) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("INSERT OR REPLACE INTO meta (`key`, value) VALUES (?, ?)", (key, value))
        return int(getattr(cur, "rowcount", 0) or 0)


def meta_delete_keys(keys) -> int:
    _keys = [str(k) for k in (keys or []) if k]
    if not _keys:
        return 0
    ph = ",".join(["?"] * len(_keys))
    with _any_cursor(write=True) as c:
        cur = c.execute(f"DELETE FROM meta WHERE `key` IN ({ph})", _keys)
        return int(getattr(cur, "rowcount", 0) or 0)


def meta_keys_like(prefix: str) -> list[str]:
    with _any_cursor() as c:
        c.execute("SELECT `key` FROM meta WHERE `key` LIKE ?", (f"{prefix}%",))
        return [r[0] for r in (c.fetchall() or [])]



def alerts_task_inflight(stuck_bound: str, progress_bound: str = "") -> list[tuple]:
    if not progress_bound:
        progress_bound = stuck_bound
    queued: dict[str, int] = {}
    stuck: dict[str, int] = {}
    running: set[str] = set()
    with _any_cursor() as c:
        c.execute(_any_sql("alerts_task_queued_counts"))
        for repo_key, n in (c.fetchall() or []):
            queued[repo_key] = queued.get(repo_key, 0) + int(n or 0)
        c.execute(_any_sql("alerts_task_stuck_candidates"))
        candidates = [tuple(r) for r in (c.fetchall() or [])]
        c.execute(_any_sql("alerts_task_stuck_messages"))
        progress = _last_progress_map(c.fetchall() or [])
    for repo_key, tid, started_at in candidates:
        running.add(repo_key)
        if _task_stuck_dual_bound(started_at, progress.get(str(tid)),
                                  stuck_bound, progress_bound):
            stuck[repo_key] = stuck.get(repo_key, 0) + 1
    return [(repo_key, queued.get(repo_key, 0), stuck.get(repo_key, 0))
            for repo_key in sorted(set(queued) | running)]


def alerts_task_waiting_claim(wait_cutoff: str, no_session_cutoff: str = "") -> list[tuple]:
    from src.domains.runtime.engine.queue_timeline import (
        PHASE_CLAIMED_NO_SESSION,
        PHASE_WAITING_CLAIM,
        classify_waiting_phase,
        parse_epoch,
        queue_baseline_epoch,
    )
    from src.domains.runtime.engine.waiting_claim import serial_holders

    _wait_cut = parse_epoch(wait_cutoff)
    _ns_cut = (parse_epoch(no_session_cutoff)
               if str(no_session_cutoff or "").strip() else _wait_cut)
    if _wait_cut is None:
        return []
    if _ns_cut is None:
        _ns_cut = _wait_cut
    counts: dict[str, int] = {}
    with _any_cursor() as c:
        def _has_col(col: str) -> bool:
            try:
                c.execute(f"SELECT {col} FROM agent_tasks WHERE 1=0")
                return True
            except Exception:
                return False

        serial_sel = "serial_wait_since" if _has_col("serial_wait_since") else "''"
        try:
            has_serial = _table_has_column(c, "agent_tasks", "serial_wait_since")
        except Exception:  # noqa: BLE001 - 旧库缺列按缺失处理（基线回落 created_at）
            has_serial = False
        serial_sel = "serial_wait_since" if has_serial else "''"
        try:
            rows = c.execute(
                "SELECT id, status, repo_key, created_at, " + serial_sel + ", "
                + "runtime_session_id FROM agent_tasks"
                " WHERE repo_key IS NOT NULL AND repo_key != ''"
                "   AND status IN ('queued','dispatched')"
                "   AND (started_at IS NULL OR started_at='')").fetchall()
        except Exception as e:
            log.warning(f"alerts_task_waiting_claim: scan failed: {e}")
            return []
        _rows = rows or []
        # Issue #7231 R1：一次批量取占槽兄弟，替换逐行 serial_holder 的跨主机往返。
        holders = serial_holders(c, [str(r[0]) for r in _rows])
        for (tid, status, repo_key, created_at, serial_wait_since,
             runtime_session_id) in _rows:
            phase, _ = classify_waiting_phase(
                status=status, runtime_session_id=runtime_session_id, waited_seconds=None)
            if phase == PHASE_CLAIMED_NO_SESSION:
                cutoff = _ns_cut
            elif phase == PHASE_WAITING_CLAIM:
                cutoff = _wait_cut
            else:
                continue
            baseline = queue_baseline_epoch(created_at, serial_wait_since)
            if baseline is None or baseline > cutoff:
                continue
            _holder = None if holders is None else holders.get(str(tid), "")
            if _holder is None or _holder:
                continue
            counts[repo_key] = counts.get(repo_key, 0) + 1
    return list(counts.items())


def waiting_claim_thresholds() -> tuple[int, int]:
    from src.domains.runtime.engine.waiting_claim import thresholds
    _wait, _no_session, _ = thresholds()
    return int(_wait), int(_no_session)


def idle_engine_threshold() -> int:
    from src.domains.runtime.engine.waiting_claim import idle_threshold_seconds
    return int(idle_threshold_seconds())


def _triage_fetch_waiting(c, keys: list[str], limit: int, ph: str) -> list[tuple]:
    """queue_triage 取数层：本页等待任务行（``serial_wait_since`` 缺列时回落 ``''``）。"""
    try:
        has_serial = _table_has_column(c, "agent_tasks", "serial_wait_since")
    except Exception:  # noqa: BLE001 - 旧库缺列按缺失处理
        has_serial = False
    serial_sel = "serial_wait_since" if has_serial else "''"
    try:
        return c.execute(
            "SELECT id, status, agent_type, repo_key, runtime_id, created_at, "
            + serial_sel + ", started_at, runtime_session_id, event_seq "
            "FROM agent_tasks WHERE repo_key IN (" + ph + ") "
            "AND status IN ('queued','dispatched') "
            "AND (started_at IS NULL OR started_at='') "
            "ORDER BY created_at ASC LIMIT " + str(limit),
            tuple(keys)).fetchall()
    except Exception as e:  # noqa: BLE001 - 面板读失败降级为空
        log.warning(f"queue_triage: waiting task scan failed: {e}")
        return []


def _triage_first_messages_at(c, task_ids: list[str]) -> dict[str, str]:
    """批量取每个任务的首条消息时间（一条 ``IN`` + ``GROUP BY``，替换逐行往返）。"""
    tids = [str(t) for t in (task_ids or []) if str(t or "").strip()]
    if not tids:
        return {}
    _ph = ",".join("?" * len(tids))
    try:
        rows = c.execute(
            "SELECT task_id, MIN(created_at) FROM task_messages "
            "WHERE task_id IN (" + _ph + ") GROUP BY task_id",
            tuple(tids)).fetchall()
        return {str(r[0]): str(r[1] or "") for r in (rows or [])}
    except Exception as e:  # noqa: BLE001 - 与逐行版本一致：读失败按无首条消息
        log.warning(f"queue_triage: first message scan failed: {e}")
        return {}


def _triage_build_waiting(c, rows, *, now: float, wait_threshold_seconds: int,
                          no_session_timeout_seconds: int) -> list[dict]:
    """queue_triage 判定层：批量取占槽兄弟/首条消息后逐行给出等待任务时间线。"""
    from src.domains.runtime.engine.queue_timeline import (
        PHASE_CLAIMED_NO_SESSION,
        build_timeline, classify_waiting_phase, queue_baseline_epoch,
    )
    from src.domains.runtime.engine.waiting_claim import serial_holders

    _rows = rows or []
    tids = [str(r[0]) for r in _rows]
    # Issue #7231 R1：占槽兄弟与首条消息各一条批量查询，往返次数不再随行数线性增长。
    holders = serial_holders(c, tids)
    first_msgs = _triage_first_messages_at(c, tids)
    waiting: list[dict] = []
    for (tid, status, agent_type, repo_key, runtime_id, created_at,
         serial_wait_since, started_at, runtime_session_id,
         event_seq) in _rows:
        baseline = queue_baseline_epoch(created_at, serial_wait_since)
        waited = (None if baseline is None
                  else int(round(max(0.0, now - baseline))))
        holder = None if holders is None else holders.get(str(tid), "")
        phase, breached = classify_waiting_phase(
            status=status, task_started_at=started_at,
            runtime_session_id=runtime_session_id, waited_seconds=waited,
            wait_timeout_seconds=int(wait_threshold_seconds),
            no_session_timeout_seconds=int(no_session_timeout_seconds),
            serialized=bool(holder))
        if holder is None:
            # 占槽判定不可得（瞬时 DB 错误）：面板不把它画成越界，与 sweeper/告警同口径；
            # 同一「不可判」事实只留一种表达（与 probe_waiting_claim 一致，phase 置空）。
            breached = False
            phase = None
        timeline = build_timeline(
            created_at=created_at, serial_wait_since=serial_wait_since,
            task_started_at=started_at, status=status,
            first_message_at=first_msgs.get(str(tid), ""),
            now=now)
        waiting.append({
            "task_id": str(tid),
            "status": status,
            "agent_type": agent_type or "",
            "repo_key": repo_key or "",
            "runtime_id": int(runtime_id or 0),
            "event_seq": int(event_seq or 0),
            "phase": phase,
            "breached": bool(breached),
            "waited_seconds": waited,
            "threshold_seconds": (int(no_session_timeout_seconds)
                                  if phase == PHASE_CLAIMED_NO_SESSION
                                  else int(wait_threshold_seconds)),
            "serial_holder": holder,
            **timeline,
        })
    return waiting


def _triage_idle_runtimes(c, keys: list[str], ph: str, now: float,
                          idle_threshold_seconds: int, visible_creds,
                          org_filter: str) -> list[dict]:
    """queue_triage 聚合层：在线健康、无在飞任务且空闲 ≥ 阈值的引擎。"""
    from src.domains.runtime.engine.health import derive_runtime_health as _derive_health
    from src.domains.runtime.engine.queue_timeline import parse_epoch
    from src.kernel.org_scope import normalize_org_id as _norm_org
    from src.kernel.task_states import (
        SLOT_OCCUPYING_TASK_STATUSES, TERMINAL_TASK_STATUSES,
    )

    # 可见性：凭据绑定的引擎限定在可见凭据内（`credential_id IN`），本机直连引擎
    # （`credential_id=0`）按 `agent_runtimes.org_id` 归属过滤；不再让空 repo_key 引擎
    # 跨用户/组织出现。org_id 列缺失（老库迁移未跑）时退化为仅凭据可见性约束。
    try:
        _has_runtime_org = _table_has_column(c, "agent_runtimes", "org_id")
    except Exception:  # noqa: BLE001 - 探测失败按缺列处理
        _has_runtime_org = False
    _runtime_cols = ("id, name, display_name, repo_key, credential_id, status, "
                     "healthy, last_seen_at" + (", org_id" if _has_runtime_org else ""))
    _cred_ids = sorted({int(x) for x in (visible_creds or [])})
    _rt_params: list = list(keys)
    if _cred_ids:
        _cph = ",".join("?" * len(_cred_ids))
        _vis_clause = f" AND (credential_id IN ({_cph}) OR COALESCE(credential_id,0)=0)"
        _rt_params.extend(_cred_ids)
    else:
        _vis_clause = " AND COALESCE(credential_id,0)=0"
    try:
        _runtimes = c.execute(
            "SELECT " + _runtime_cols + " FROM agent_runtimes "
            "WHERE status='online' AND healthy=1 "
            "AND (repo_key IS NULL OR repo_key='' OR repo_key IN (" + ph + "))"
            + _vis_clause,
            tuple(_rt_params)).fetchall()
    except Exception as e:  # noqa: BLE001
        log.warning(f"queue_triage: runtime scan failed: {e}")
        _runtimes = []
    _rids = [int(r[0]) for r in (_runtimes or []) if r and r[0] is not None]
    _inflight: dict[int, int] = {}
    _last_done: dict[int, str] = {}
    # 在飞 = 已占用并发槽的活动态；queued 尚未占槽。与认领侧空槽判定同源
    # （kernel.task_states.SLOT_OCCUPYING_TASK_STATUSES）。
    _inflight_statuses = SLOT_OCCUPYING_TASK_STATUSES
    _terminal_statuses = TERMINAL_TASK_STATUSES
    if _rids:
        _rph = ",".join("?" * len(_rids))
        _iph = ",".join("?" * len(_inflight_statuses))
        _tph = ",".join("?" * len(_terminal_statuses))
        try:
            for rid, n in c.execute(
                    "SELECT runtime_id, COUNT(*) FROM agent_tasks "
                    "WHERE runtime_id IN (" + _rph + ") "
                    "AND status IN (" + _iph + ") "
                    "GROUP BY runtime_id",
                    (*_rids, *_inflight_statuses)).fetchall():
                _inflight[int(rid)] = int(n or 0)
        except Exception as e:  # noqa: BLE001
            log.debug(f"queue_triage: inflight scan failed: {e}")
        try:
            for rid, last_at in c.execute(
                    "SELECT runtime_id, MAX(completed_at) FROM agent_tasks "
                    "WHERE runtime_id IN (" + _rph + ") "
                    "AND status IN (" + _tph + ") "
                    "GROUP BY runtime_id",
                    (*_rids, *_terminal_statuses)).fetchall():
                if last_at:
                    _last_done[int(rid)] = str(last_at)
        except Exception as e:  # noqa: BLE001
            log.debug(f"queue_triage: last-done scan failed: {e}")
    idle: list[dict] = []
    for _row in (_runtimes or []):
        rid, name, display_name, r_repo, _cid = (
            _row[0], _row[1], _row[2], _row[3], _row[4])
        _rstatus, _rlast = _row[5], _row[7]
        _rorg = _row[8] if _has_runtime_org else ""
        rid = int(rid)
        _cid = int(_cid or 0)
        if _cid:
            # 远端引擎：在线新鲜度与 overview 同源，reaper 翻 offline 前的窗口内
            # 不再把 stale 心跳画成 idle（F1）。
            if _derive_health(str(_rstatus or ""), _rlast, now) != "online":
                continue
        elif _has_runtime_org:
            # 本机直连引擎无凭据可判：按 org 归属。个人口径只见未归属（平台共享）行，
            # 团队口径可见未归属行与本组织行。
            _row_org = _norm_org(_rorg)
            _allowed = (("", org_filter) if org_filter else ("",))
            if _row_org not in _allowed:
                continue
        if _inflight.get(rid, 0) > 0:
            continue
        last_at = _last_done.get(rid, "")
        last_epoch = parse_epoch(last_at)
        if last_epoch is None:
            continue  # 无历史终态 → 空闲时长不可判定，不伪造
        idle_seconds = int(round(max(0.0, now - last_epoch)))
        if idle_seconds < int(idle_threshold_seconds):
            continue
        idle.append({
            "runtime_id": rid,
            "name": name or "",
            "display_name": display_name or "",
            "repo_key": r_repo or "",
            "idle_seconds": idle_seconds,
            "last_task_at": last_at,
        })
    return idle


def queue_triage(*, repo_keys: list[str], wait_threshold_seconds: int | None = None,
                 no_session_timeout_seconds: int | None = None,
                 idle_threshold_seconds: int | None = None, limit: int = 100,
                 now: float | None = None, org_id: str = "", personal_org: bool = True,
                 uname: str = "") -> dict:
    import time as _time
    from src.kernel.org_scope import normalize_org_id as _norm_org
    from src.kernel.task_states import (
        SLOT_OCCUPYING_TASK_STATUSES, TERMINAL_TASK_STATUSES,
    )

    _now = _time.time() if now is None else float(now)
    _keys = [str(k) for k in (repo_keys or []) if str(k or "").strip()]
    if wait_threshold_seconds is None or no_session_timeout_seconds is None:
        _tw, _tn = waiting_claim_thresholds()
        if wait_threshold_seconds is None:
            wait_threshold_seconds = _tw
        if no_session_timeout_seconds is None:
            no_session_timeout_seconds = _tn
    if idle_threshold_seconds is None:
        idle_threshold_seconds = idle_engine_threshold()
    out = {
        "generated_at": "",
        "wait_threshold_seconds": int(wait_threshold_seconds),
        "no_session_timeout_seconds": int(no_session_timeout_seconds),
        "idle_threshold_seconds": int(idle_threshold_seconds),
        "summary": {"waiting_total": 0, "breached_total": 0, "idle_runtimes": 0,
                    "waiting_while_idle": 0},
        "waiting": [],
        "idle_runtimes": [],
        "waiting_while_idle": [],
    }
    if not _keys:
        return out

    _ph = ",".join("?" * len(_keys))
    from src.domains.runtime.engine.waiting_claim import (
        TRIAGE_LIMIT_DEFAULT, TRIAGE_LIMIT_MAX)
    _limit = max(1, min(int(limit or TRIAGE_LIMIT_DEFAULT), TRIAGE_LIMIT_MAX))

    def _has_col(c, col: str) -> bool:
        try:
            c.execute(f"SELECT {col} FROM agent_tasks WHERE 1=0")
            return True
        except Exception:
            return False

    def _first_message_at(c, task_id: str) -> str:
        try:
            row = c.execute("SELECT MIN(created_at) FROM task_messages WHERE task_id=?",
                            (task_id,)).fetchone()
            return str((row[0] if row else "") or "")
        except Exception:
            return ""

    # 分页初值集中在 waiting_claim.TRIAGE_LIMIT_{DEFAULT,MAX}，显式参数可覆盖；
    # 路由层消费同一常量，两层不再各自写死。
    _limit = max(1, min(int(limit or TRIAGE_LIMIT_DEFAULT), TRIAGE_LIMIT_MAX))

    from datetime import datetime as _dt, timezone as _tz  # noqa: F401 - 局部保持零顶层依赖
    out["generated_at"] = _dt.fromtimestamp(_now, _tz.utc).isoformat()

    try:
        _visible_creds = credential_ids_visible(
            org_id=org_id, personal_org=bool(personal_org), uname=uname, repo_keys=_keys)
    except Exception as e:
        log.warning(f"queue_triage: credential visibility failed: {e}")
        _visible_creds = []
    _org_filter = "" if personal_org else _norm_org(org_id)

    from src.domains.runtime.engine.queue_timeline import (
        PHASE_CLAIMED_NO_SESSION,
        build_timeline, classify_waiting_phase, parse_epoch,
        queue_baseline_epoch,
    )
    from src.domains.runtime.engine.waiting_claim import serial_holder
    from src.domains.runtime.engine.health import derive_runtime_health as _derive_health

    with _any_cursor() as c:
        serial_sel = "serial_wait_since" if _has_col(c, "serial_wait_since") else "''"
        try:
            rows = c.execute(
                "SELECT id, status, agent_type, repo_key, runtime_id, created_at, "
                + serial_sel + ", started_at, runtime_session_id, event_seq "
                "FROM agent_tasks WHERE repo_key IN (" + _ph + ") "
                "AND status IN ('queued','dispatched') "
                "AND (started_at IS NULL OR started_at='') "
                "ORDER BY created_at ASC LIMIT " + str(_limit),
                tuple(_keys)).fetchall()
        except Exception as e:
            log.warning(f"queue_triage: waiting task scan failed: {e}")
            rows = []

        for (tid, status, agent_type, repo_key, runtime_id, created_at,
             serial_wait_since, started_at, runtime_session_id,
             event_seq) in (rows or []):
            baseline = queue_baseline_epoch(created_at, serial_wait_since)
            waited = (None if baseline is None
                      else int(round(max(0.0, _now - baseline))))
            holder = serial_holder(c, tid)
            phase, breached = classify_waiting_phase(
                status=status, task_started_at=started_at,
                runtime_session_id=runtime_session_id, waited_seconds=waited,
                wait_timeout_seconds=int(wait_threshold_seconds),
                no_session_timeout_seconds=int(no_session_timeout_seconds),
                serialized=bool(holder))
            if holder is None:
                breached = False
                phase = None
            timeline = build_timeline(
                created_at=created_at, serial_wait_since=serial_wait_since,
                task_started_at=started_at, status=status,
                first_message_at=_first_message_at(c, tid),
                now=_now)
            out["waiting"].append({
                "task_id": str(tid),
                "status": status,
                "agent_type": agent_type or "",
                "repo_key": repo_key or "",
                "runtime_id": int(runtime_id or 0),
                "event_seq": int(event_seq or 0),
                "phase": phase,
                "breached": bool(breached),
                "waited_seconds": waited,
                "threshold_seconds": (int(no_session_timeout_seconds)
                                      if phase == PHASE_CLAIMED_NO_SESSION
                                      else int(wait_threshold_seconds)),
                "serial_holder": holder,
                **timeline,
            })

        try:
            _has_runtime_org = _table_has_column(c, "agent_runtimes", "org_id")
        except Exception:
            _has_runtime_org = False
        _runtime_cols = ("id, name, display_name, repo_key, credential_id, status, "
                         "healthy, last_seen_at" + (", org_id" if _has_runtime_org else ""))
        _cred_ids = sorted({int(x) for x in (_visible_creds or [])})
        _rt_params: list = list(_keys)
        if _cred_ids:
            _cph = ",".join("?" * len(_cred_ids))
            _vis_clause = f" AND (credential_id IN ({_cph}) OR COALESCE(credential_id,0)=0)"
            _rt_params.extend(_cred_ids)
        else:
            _vis_clause = " AND COALESCE(credential_id,0)=0"
        try:
            _runtimes = c.execute(
                "SELECT " + _runtime_cols + " FROM agent_runtimes "
                "WHERE status='online' AND healthy=1 "
                "AND (repo_key IS NULL OR repo_key='' OR repo_key IN (" + _ph + "))"
                + _vis_clause,
                tuple(_rt_params)).fetchall()
        except Exception as e:
            log.warning(f"queue_triage: runtime scan failed: {e}")
            _runtimes = []
        _rids = [int(r[0]) for r in (_runtimes or []) if r and r[0] is not None]
        _inflight: dict[int, int] = {}
        _last_done: dict[int, str] = {}
        _inflight_statuses = SLOT_OCCUPYING_TASK_STATUSES
        _terminal_statuses = TERMINAL_TASK_STATUSES
        if _rids:
            _rph = ",".join("?" * len(_rids))
            _iph = ",".join("?" * len(_inflight_statuses))
            _tph = ",".join("?" * len(_terminal_statuses))
            try:
                for rid, n in c.execute(
                        "SELECT runtime_id, COUNT(*) FROM agent_tasks "
                        "WHERE runtime_id IN (" + _rph + ") "
                        "AND status IN (" + _iph + ") "
                        "GROUP BY runtime_id",
                        (*_rids, *_inflight_statuses)).fetchall():
                    _inflight[int(rid)] = int(n or 0)
            except Exception as e:
                log.debug(f"queue_triage: inflight scan failed: {e}")
            try:
                for rid, last_at in c.execute(
                        "SELECT runtime_id, MAX(completed_at) FROM agent_tasks "
                        "WHERE runtime_id IN (" + _rph + ") "
                        "AND status IN (" + _tph + ") "
                        "GROUP BY runtime_id",
                        (*_rids, *_terminal_statuses)).fetchall():
                    if last_at:
                        _last_done[int(rid)] = str(last_at)
            except Exception as e:
                log.debug(f"queue_triage: last-done scan failed: {e}")
        for _row in (_runtimes or []):
            rid, name, display_name, r_repo, _cid = (
                _row[0], _row[1], _row[2], _row[3], _row[4])
            _rstatus, _rlast = _row[5], _row[7]
            _rorg = _row[8] if _has_runtime_org else ""
            rid = int(rid)
            _cid = int(_cid or 0)
            if _cid:
                if _derive_health(str(_rstatus or ""), _rlast, _now) != "online":
                    continue
            elif _has_runtime_org:
                _row_org = _norm_org(_rorg)
                _allowed = (("", _org_filter) if _org_filter else ("",))
                if _row_org not in _allowed:
                    continue
            if _inflight.get(rid, 0) > 0:
                continue
            last_at = _last_done.get(rid, "")
            last_epoch = parse_epoch(last_at)
            if last_epoch is None:
                continue
            idle_seconds = int(round(max(0.0, _now - last_epoch)))
            if idle_seconds < int(idle_threshold_seconds):
                continue
            out["idle_runtimes"].append({
                "runtime_id": rid,
                "name": name or "",
                "display_name": display_name or "",
                "repo_key": r_repo or "",
                "idle_seconds": idle_seconds,
                "last_task_at": last_at,
            })
        rows = _triage_fetch_waiting(c, _keys, _limit, _ph)
        out["waiting"] = _triage_build_waiting(
            c, rows, now=_now,
            wait_threshold_seconds=int(wait_threshold_seconds),
            no_session_timeout_seconds=int(no_session_timeout_seconds))
        out["idle_runtimes"] = _triage_idle_runtimes(
            c, _keys, _ph, _now, int(idle_threshold_seconds),
            _visible_creds, _org_filter)

    _idle_ids = {r["runtime_id"] for r in out["idle_runtimes"]}
    out["waiting_while_idle"] = [
        w["task_id"] for w in out["waiting"]
        if int(w.get("runtime_id") or 0) in _idle_ids
    ]
    out["summary"] = {
        "waiting_total": len(out["waiting"]),
        "breached_total": sum(1 for w in out["waiting"] if w.get("breached")),
        "idle_runtimes": len(out["idle_runtimes"]),
        "waiting_while_idle": len(out["waiting_while_idle"]),
    }
    return out


def alerts_task_terminal(fail_cutoff: str) -> list[tuple]:
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, status, COUNT(*) FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status IN ('completed','failed','cancelled')"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            " GROUP BY repo_key, status", (fail_cutoff,))
        return [tuple(r) for r in (c.fetchall() or [])]


def issue_awaiting_input_rows(limit: int = 500) -> list[tuple]:
    from src.domains.runtime.awaiting_input import AWAITING_INPUT_STATUS
    from src.kernel.issue_ident import canonical_issue_ref, normalize_issue_ident
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    placeholders = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, issue_number, user_id, updated_at, assignee, created_by "
            "FROM issue WHERE status=? ORDER BY id DESC LIMIT ?",
            (AWAITING_INPUT_STATUS, max(1, int(limit))))
        rows = [tuple(r) for r in (c.fetchall() or [])]
        if not rows:
            return []
        c.execute(
            f"SELECT DISTINCT repo_key, issue_id FROM agent_tasks "
            f"WHERE status IN ({placeholders})", ACTIVE_TASK_STATUSES)
        live = {(str(r[0] or "").strip(), str(r[1] or "").strip())
                for r in (c.fetchall() or [])}
    out = []
    for r in rows:
        ident = normalize_issue_ident(r[1])
        if not ident:
            continue
        if (str(r[0] or "").strip(), canonical_issue_ref(ident)) in live:
            continue
        out.append(r)
    return out


def alerts_issue_awaiting_input_stale(warn_hours=None, sla_hours=None,
                                      scan_limit: int = 500) -> dict | None:
    from src.domains.runtime.awaiting_input import (
        AWAITING_INPUT_SLA_HOURS,
        AWAITING_INPUT_WARN_HOURS,
        native_issue_key,
        read_states_bulk,
    )
    warn_h = (AWAITING_INPUT_WARN_HOURS if warn_hours is None
              else float(warn_hours))
    sla_h = AWAITING_INPUT_SLA_HOURS if sla_hours is None else float(sla_hours)
    try:
        rows = issue_awaiting_input_rows(scan_limit)
    except Exception as e:  # noqa: BLE001
        log.warning(f"alerts_issue_awaiting_input_stale scan failed: {e}")
        return None
    pairs = [(str(r[0] or "").strip(), str(r[1] or "").strip()) for r in rows]
    states = read_states_bulk(pairs)
    out: dict = {}
    for repo_key, issue_number, _user_id, _updated_at, _assignee, _created_by in rows:
        repo = str(repo_key or "").strip()
        num = str(issue_number or "").strip()
        if not repo or not num:
            continue
        st = states.get((repo, native_issue_key(num))) or {}
        if st.get("read_failed"):
            return None
        age_h = st.get("age_hours")
        if age_h is None:
            continue
        m = out.setdefault(repo, {"over_warn": 0, "over_sla": 0, "items": []})
        over_warn = age_h > warn_h
        over_sla = age_h > sla_h
        if over_warn:
            m["over_warn"] += 1
        if over_sla:
            m["over_sla"] += 1
        if over_warn:
            m["items"].append({"issue": num, "age_hours": round(age_h, 1),
                               "over_sla": over_sla})
    return out


def agent_tasks_terminal_any(since_iso: str) -> bool:
    with _any_cursor() as c:
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE status IN ('completed','failed','cancelled')"
            " AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            " LIMIT 1", (since_iso,))
        return c.fetchone() is not None


def alerts_task_timeout(fail_cutoff: str, signature: str) -> list[tuple]:
    like = f"%{signature}%"
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, COUNT(*) FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status='failed'"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            "   AND (result_text LIKE ? OR errors LIKE ?)"
            " GROUP BY repo_key", (fail_cutoff, like, like))
        return [tuple(r) for r in (c.fetchall() or [])]


HANDOFF_MISSING_SIGNATURE = "HANDOFF_MISSING"

HANDOFF_RECOVERED_SIGNATURE = "HANDOFF_RECOVERED"


def alerts_completed_no_handoff_split(
        window_cutoff: str, presence_cutoff: str,
        signature: str = HANDOFF_MISSING_SIGNATURE,
        recovered_signature: str = HANDOFF_RECOVERED_SIGNATURE) -> list[tuple]:
    like = f"%{signature}%"
    recovered_like = f"%{recovered_signature}%"
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, SUM(CASE WHEN completed_at >= ? THEN 1 ELSE 0 END)"
            " FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status='completed'"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            "   AND errors LIKE ?"
            "   AND errors NOT LIKE ?"
            " GROUP BY repo_key",
            (window_cutoff, presence_cutoff, like, recovered_like))
        return [(r[0], int(r[1] or 0)) for r in (c.fetchall() or [])]


MODEL_CONFIG_ALERT_SIGNATURE = "MODEL_CONFIG_ALERT"


def alerts_task_model_config_alert(
        cutoff: str,
        signature: str = MODEL_CONFIG_ALERT_SIGNATURE) -> list[tuple]:
    like = f"%{signature}%"
    escalated = ('%"escalated": true%', "%'escalated': True%")
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, COUNT(*) FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status='failed'"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            "   AND ((errors LIKE ? AND (errors LIKE ? OR errors LIKE ?))"
            "        OR (result_text LIKE ? AND (result_text LIKE ? OR result_text LIKE ?)))"
            " GROUP BY repo_key",
            (cutoff, like, escalated[0], escalated[1],
             like, escalated[0], escalated[1]))
        return [tuple(r) for r in (c.fetchall() or [])]


SANDBOX_SETUP_STATS_CODE = "SANDBOX_SETUP_STATS"


def _sandbox_alert_error_rows(signature: str, cutoff: str) -> list[tuple]:
    needle = str(signature or "").lower()
    like = f"%{needle}%"
    seen: set = set()
    out: list[tuple] = []
    with _any_cursor() as c:
        for column in ("completed_at", "created_at"):
            c.execute(
                f"SELECT id, repo_key, errors FROM agent_tasks"
                f" WHERE repo_key IS NOT NULL AND repo_key != ''"
                f"   AND errors IS NOT NULL AND errors != ''"
                f"   AND {column} IS NOT NULL AND {column} != '' AND {column} >= ?"
                f"   AND LOWER(errors) LIKE ?",
                (cutoff, like))
            for task_id, repo_key, errors in (c.fetchall() or []):
                if task_id in seen:
                    continue
                seen.add(task_id)
                if needle not in str(errors).lower():
                    continue
                out.append((repo_key, errors))
    return out


def alerts_sandbox_setup_metrics(cutoff: str,
                                 signature: str = SANDBOX_SETUP_STATS_CODE) -> list[tuple]:
    rows = _sandbox_alert_error_rows(signature, cutoff)
    out: dict[tuple, list[int]] = {}
    for repo_key, raw in rows:
        try:
            entries = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except Exception:
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("error_code") != signature:
                continue
            if str(entry.get("last_seen_at") or "") < cutoff:
                continue
            key = (str(repo_key), str(entry.get("reason") or "other"),
                   str(entry.get("provider") or ""))
            acc = out.setdefault(key, [0, 0, 0])
            acc[0] += int(entry.get("failed_count") or 0)
            acc[1] += int(entry.get("retry_count") or 0)
            acc[2] += int(entry.get("exhausted_count") or 0)
    return [(k[0], k[1], k[2], v[0], v[1], v[2]) for k, v in out.items()]


SANDBOX_RESOURCE_STATS_CODE = "SANDBOX_RESOURCE_STATS"


def alerts_sandbox_resource_metrics(cutoff: str,
                                    signature: str = SANDBOX_RESOURCE_STATS_CODE) -> list[tuple]:
    rows = _sandbox_alert_error_rows(signature, cutoff)
    out: dict[tuple, list[int]] = {}
    for repo_key, raw in rows:
        try:
            entries = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except Exception:
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("error_code") != signature:
                continue
            if str(entry.get("last_seen_at") or "") < cutoff:
                continue
            key = (str(repo_key), str(entry.get("reason") or "other"),
                   str(entry.get("provider") or ""))
            acc = out.setdefault(key, [0, 0, 0])
            acc[0] += int(entry.get("requeue_count") or 0)
            acc[1] += int(entry.get("throttled_count") or 0)
            acc[2] += int(entry.get("resource_count") or 0)
    return [(k[0], k[1], k[2], v[0], v[1], v[2]) for k, v in out.items()]


SANDBOX_CAPACITY_INCONSISTENT_CODE = "SANDBOX_CAPACITY_INCONSISTENT"


def alerts_sandbox_capacity_inconsistent(cutoff: str,
                                         signature: str = SANDBOX_CAPACITY_INCONSISTENT_CODE
                                         ) -> list[tuple]:
    rows = _sandbox_alert_error_rows(signature, cutoff)
    out: dict[tuple, int] = {}
    for repo_key, raw in rows:
        try:
            entries = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except Exception:
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("error_code") != signature:
                continue
            if str(entry.get("last_seen_at") or "") < cutoff:
                continue
            key = (str(repo_key), str(entry.get("provider") or ""))
            out[key] = out.get(key, 0) + int(entry.get("inconsistent_count") or 0)
    return [(k[0], k[1], v) for k, v in out.items()]


def sandbox_provider_ids_visible_to_org(org_id) -> list:
    _org = str(org_id or "").strip()
    if not _org or _org == "0":
        return None
    with _any_cursor() as c:
        c.execute("SELECT id FROM runtime_credentials WHERE org_id=?", (_org,))
        cred_ids = {str(r[0]) for r in (c.fetchall() or [])}
    if not cred_ids:
        return []
    from src.domains.mgmt.public import (sandbox_provider_credential_ids,
                                          sandbox_providers_all)
    all_rows = sandbox_providers_all() or []
    all_ids = [str(p[0]) for p in all_rows]
    if not all_ids:
        return []
    prov_cred = sandbox_provider_credential_ids(all_ids) or {}
    return [pid for pid in all_ids
            if str(prov_cred.get(pid) or 0) in cred_ids]


def sandbox_provider_active_max(provider_ids=None) -> list[tuple]:
    from src.domains.mgmt.public import sandbox_provider_capacity_rows
    keys = None if provider_ids is None else \
        [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if keys is not None and not keys:
        return []
    rows = sandbox_provider_capacity_rows(keys) or []
    out = []
    for pid, platform, mx in rows:
        try:
            active = cloud_sandboxes_active_count([pid])
        except Exception:
            active = 0
        out.append((str(pid), str(platform or ""), int(active or 0), int(mx or 0)))
    return out


def alerts_task_mutation(mut0_cutoff: str, mut1_cutoff: str) -> list[tuple]:
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, status,"
            " SUM(CASE WHEN completed_at > ? THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN completed_at > ? AND completed_at < ? THEN 1 ELSE 0 END)"
            " FROM agent_tasks WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status IN ('completed','failed','cancelled')"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            " GROUP BY repo_key, status",
            (mut0_cutoff, mut1_cutoff, mut0_cutoff, mut1_cutoff))
        return [tuple(r) for r in (c.fetchall() or [])]


def alerts_task_rows_total() -> int:
    with _any_cursor() as c:
        c.execute("SELECT COUNT(*) FROM agent_tasks")
        return int((c.fetchone() or [0])[0] or 0)


def alerts_credential_heartbeats() -> list[tuple]:
    with _any_cursor() as c:
        c.execute("SELECT status, last_seen_at FROM runtime_credentials "
                  "WHERE status != 'revoked'")
        return [tuple(r) for r in (c.fetchall() or [])]


def disk_sampler_snapshot_any() -> list[tuple]:
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT rc.id, "
                " COALESCE((SELECT MIN(ar.id) FROM agent_runtimes ar "
                "           WHERE ar.credential_id=rc.id), 0) AS runtime_id,"
                " COALESCE(NULLIF(rc.name,''), NULLIF(rc.device_name,''), 'unknown') AS host,"
                " rc.disk_avail_bytes, rc.disk_total_bytes, rc.disk_inode_avail,"
                " rc.disk_inode_total, rc.disk_reported_at, rc.disk_pressure_state"
                " FROM runtime_credentials rc WHERE rc.status != 'revoked'")
            return [tuple(r) for r in (c.fetchall() or [])]
    except Exception as e:
        log.debug(f"disk sampler snapshot skipped: {e}")
        return []


_CRED_VIS_CHUNK = 200


def _cred_visibility_where(org_id: str = "", personal_org: bool = True,
                           uname: str = "", repo_keys=None) -> tuple[str, list]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if org_id and not personal_org:
        return " AND org_id=?", [org_id]
    if keys:
        from src.kernel.repo_key import repo_key_candidates as _rkc

        _expanded: list[str] = []
        for _k in keys:
            for _c in _rkc(_k) or [_k]:
                if _c and _c not in _expanded:
                    _expanded.append(_c)
        ph = ",".join(["?"] * len(_expanded))
        return (
            " AND (scope='global' OR (scope='user' AND owner_name=?)"
            f" OR (scope='repo' AND repo_key IN ({ph}))"
            f" OR (scope='repo' AND owner_id IN ({ph}))"
            " OR id IN (SELECT credential_id FROM grape_t_runtime_credential_repos"
            f" WHERE repo_key IN ({ph}) AND runtime_credentials.scope='repo'))",
            [uname, *_expanded, *_expanded, *_expanded])
    return " AND (scope='global' OR (scope='user' AND owner_name=?))", [uname]


def credential_ids_visible(org_id: str = "", personal_org: bool = True,
                           uname: str = "", repo_keys=None) -> list[int]:
    frag, params = _cred_visibility_where(org_id, personal_org, uname, repo_keys)
    with _any_cursor() as c:
        c.execute("SELECT id FROM runtime_credentials WHERE status != 'revoked'" + frag, params)
        return [int(r[0]) for r in (c.fetchall() or [])]


def runtime_credentials_visible_rows(org_id: str = "", personal_org: bool = True,
                                     uname: str = "", repo_keys=None) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    rows: dict[int, tuple] = {}
    if org_id and not personal_org:
        chunks: list[list[str]] = [keys]
    else:
        chunks = [keys[i:i + _CRED_VIS_CHUNK] for i in range(0, len(keys), _CRED_VIS_CHUNK)]
    for chunk in chunks or [[]]:
        frag, params = _cred_visibility_where(org_id, personal_org, uname, chunk)
        with _any_cursor() as c:
            c.execute("SELECT id, device_name, name FROM runtime_credentials"
                      " WHERE status != 'revoked'" + frag, params)
            for r in (c.fetchall() or []):
                rows[int(r[0])] = tuple(r)
    return [rows[k] for k in sorted(rows)]



_OBS_OVERVIEW_TASK_QUERY = (
    "SELECT id, status, repo_key, agent_type, created_at, started_at, completed_at"
    " FROM agent_tasks WHERE repo_key IN ({ph})")
_OBS_OVERVIEW_TASK_QUERY_SINCE = _OBS_OVERVIEW_TASK_QUERY + (
    " AND (created_at >= ? OR completed_at >= ? OR status IN ('queued','dispatched'))")

_OBS_OVERVIEW_CREDENTIAL_STATUS_QUERY = (
    "SELECT status, last_seen_at, id FROM runtime_credentials WHERE status != 'revoked'")


def obs_overview_task_rows_any(repo_keys, since: str = "") -> list[tuple]:
    keys: list[str] = []
    seen: set[str] = set()
    for k in (repo_keys or []):
        s = str(k or "")
        if not s or s in seen:
            continue
        seen.add(s)
        keys.append(s)
    out: list[tuple] = []
    since = str(since or "")
    for i in range(0, len(keys), _CRED_VIS_CHUNK):
        part = keys[i:i + _CRED_VIS_CHUNK]
        ph = ", ".join(["?", ] * len(part))
        sql = _OBS_OVERVIEW_TASK_QUERY.replace("{ph}", ph)
        args: list[Any] = list(part)
        if since:
            sql += (" AND (created_at >= ? OR completed_at >= ?"
                    " OR status IN ('queued','dispatched'))")
            args.extend([since, since])
        with _any_cursor() as c:
            c.execute(sql, tuple(args))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def dashboard_recent_events_any(repo_keys, agent_types, per_type_limit: int = 2,
                                overall_limit: int = 5) -> dict:
    keys = [str(k) for k in (repo_keys or []) if k]
    types = [str(t) for t in (agent_types or []) if t]
    if not keys:
        return {"overall": [], "by_type": []}
    ph = ", ".join(["?"] * len(keys))
    sel = "seq, event_type, agent_type, title, summary, status, created_at"
    lim = max(1, int(per_type_limit))
    ol = max(1, int(overall_limit))
    parts: list[str] = [
        f"SELECT 'all' AS k, {sel} FROM ("
        f"SELECT {sel} FROM events WHERE repo_key IN ({ph})"
        f" ORDER BY seq DESC LIMIT {ol}) AS overall_events"]
    args: list[Any] = list(keys)
    for atype in types:
        parts.append(
            f"SELECT 'type' AS k, {sel} FROM ("
            f"SELECT {sel} FROM events WHERE repo_key IN ({ph}) AND agent_type=?"
            f" ORDER BY seq DESC LIMIT {lim}) AS type_events")
        args.extend(keys)
        args.append(atype)
    sql = " UNION ALL ".join(parts)
    with _any_cursor() as c:
        c.execute(sql, tuple(args))
        rows = [tuple(r) for r in (c.fetchall() or [])]
    overall = [r[1:] for r in rows if r[0] == "all"]
    by_type = [r[1:] for r in rows if r[0] == "type"]
    return {"overall": overall, "by_type": by_type}


def obs_overview_credential_status_rows_any(org_id: str = "", personal_org: bool = True,
                                            uname: str = "", repo_keys=None) -> list[tuple]:
    keys = [str(k) for k in (repo_keys or []) if k]
    rows: dict[Any, tuple] = {}
    if org_id and not personal_org:
        chunks: list[list[str]] = [[]]
    else:
        chunks = [keys[i:i + _CRED_VIS_CHUNK] for i in range(0, len(keys), _CRED_VIS_CHUNK)]
    for chunk in chunks or [[]]:
        frag, params = _cred_visibility_where(org_id, personal_org, uname, chunk)
        with _any_cursor() as c:
            c.execute(_OBS_OVERVIEW_CREDENTIAL_STATUS_QUERY + frag, params)
            for r in (c.fetchall() or []):
                rows[r[2]] = (r[0], r[1])
    return [rows[k] for k in sorted(rows)]



def task_issue_repo(task_id: str):
    with _any_cursor() as c:
        c.execute("SELECT issue_id, repo_key FROM agent_tasks WHERE id=? LIMIT 1", (task_id,))
        return c.fetchone()


def resolve_target_repo_any(repo_key: str, issue_number="", scene_id: str = "",
                            carried: dict | None = None) -> dict:
    """场景声明的目标实现仓 ``{"repo_key","branch","source"}``（Issue #6471）。

    委托 ``target_repo_dispatch.resolve_target_repo``（唯一解析实现），让跨域调用方
    （mgmt 换券、api 会话作用域）复用同一解析口径：显式 ``target_repo`` > 标注 role
    的 ``linked_repos`` > ``carried`` > Issue 正文声明 > 回退宿主仓。解析异常一律
    回退宿主仓，绝不放宽授权。
    """
    from src.domains.runtime.engine.target_repo_dispatch import resolve_target_repo
    return resolve_target_repo(repo_key, scene_id, issue_number, carried=carried)


def skills_by_ids(skill_ids) -> list[tuple]:
    ids = [int(i) for i in (skill_ids or []) if str(i).strip()]
    if not ids:
        return []
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(f"SELECT id, skill_name, display_name, agent_type, description, scope "
                  f"FROM skill WHERE id IN ({ph}) AND is_active=1", ids)
        return [tuple(r) for r in (c.fetchall() or [])]


def skills_by_names_scoped(skill_names, scopes=("official", "repo")) -> list[tuple]:
    names = [str(n).strip() for n in (skill_names or []) if str(n).strip()]
    scopes = tuple(str(s) for s in (scopes or ()) if str(s))
    if not names or not scopes:
        return []
    ph = ",".join(["?"] * len(names))
    sph = ",".join(["?"] * len(scopes))
    _SCOPE_ALLOW = ("official", "repo")
    _bad = [s for s in scopes if s not in _SCOPE_ALLOW]
    if _bad:
        raise ValueError(f"unsupported skill scope(s): {_bad}; allowed: {_SCOPE_ALLOW}")
    order = " ".join([f"WHEN ? THEN {k}" for k in range(len(scopes))])
    with _any_cursor() as c:
        c.execute(
            f"SELECT id, skill_name, display_name, agent_type, description, scope "
            f"FROM skill WHERE skill_name IN ({ph}) AND is_active=1 AND scope IN ({sph}) "
            f"ORDER BY CASE scope {order} ELSE {len(scopes)} END, id ASC",
            list(names) + list(scopes) + list(scopes))
        return [tuple(r) for r in (c.fetchall() or [])]


def resolve_skills_by_names(skill_names, scopes=("official", "repo")) -> dict:
    out = {}
    for row in skills_by_names_scoped(skill_names, scopes):
        out.setdefault(str(row[1]), row)
    return out


def skill_names_active_scoped(skill_names, scopes=("official", "repo")) -> set:
    return set(resolve_skills_by_names(skill_names, scopes).keys())


def skill_ids_by_names(skill_names, scopes=("official", "repo")) -> dict:
    return {n: int(r[0]) for n, r in resolve_skills_by_names(skill_names, scopes).items()}


def skill_ids_active(skill_ids) -> list[int]:
    ids = [int(i) for i in (skill_ids or []) if str(i).strip()]
    if not ids:
        return []
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(f"SELECT id FROM skill WHERE id IN ({ph}) AND is_active=1", ids)
        return [int(r[0]) for r in (c.fetchall() or [])]


def scene_skill_search(user_id: str, repo_key: str, q: str = "", scope: str = "",
                       page: int = 1, page_size: int = 50, agent_type: str = "") -> tuple:
    where = ["(scope='official' OR (scope='user' AND owner_id=?) OR (scope='repo' AND owner_id=?))"]
    params: list = [user_id, repo_key]
    if agent_type:
        where.append("(agent_type=? OR agent_type='' OR agent_type IS NULL)")
        params.append(agent_type)
    if q:
        where.append("(skill_name LIKE ? OR display_name LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    if scope:
        where.append("scope=?")
        params.append(scope)
    where_sql = " AND ".join(where)
    with _any_cursor() as c:
        c.execute(f"SELECT COUNT(*) FROM skill WHERE {where_sql}", params)
        total = int((c.fetchone() or [0])[0] or 0)
        offset = max(0, (int(page) - 1) * int(page_size))
        c.execute(
            "SELECT id, skill_name, display_name, scope, owner_id, description, agent_type "
            f"FROM skill WHERE {where_sql} ORDER BY scope, skill_name LIMIT ? OFFSET ?",
            params + [int(page_size), offset])
        return total, [tuple(r) for r in (c.fetchall() or [])]


def autopilot_skill_candidates(user_id: str, repo_key: str, q: str = "",
                               scope: str = "") -> list[dict]:
    _rk = str(repo_key or "").strip()
    _uid = str(user_id or "")
    if not _rk:
        return []
    conds = [
        "is_active=1",
        "("
        "(scope='repo' AND owner_id=?) OR "
        "(scope='official' AND (agent_type='' OR agent_type IS NULL OR agent_type='auto')) OR "
        "(scope='user' AND owner_id=? AND (agent_type='' OR agent_type IS NULL OR agent_type='auto'))"
        ")",
    ]
    params: list = [_rk, _uid]
    _q = (q or "").strip()
    if _q:
        conds.append("(skill_name LIKE ? OR display_name LIKE ? OR description LIKE ?)")
        _like = f"%{_q}%"
        params.extend([_like, _like, _like])
    _scope = (scope or "").strip()
    if _scope:
        conds.append("scope=?")
        params.append(_scope)
    order_by = ("ORDER BY CASE scope WHEN 'repo' THEN 0 WHEN 'official' THEN 1 "
                "WHEN 'user' THEN 2 ELSE 9 END, skill_name")
    with _any_cursor() as c:
        c.execute(
            "SELECT id, skill_name, display_name, scope, owner_id, description, agent_type "
            f"FROM skill WHERE {' AND '.join(conds)} {order_by}", params)
        rows = [tuple(r) for r in (c.fetchall() or [])]
    return [{"id": r[0], "skill_name": r[1], "display_name": r[2] or r[1],
             "scope": r[3] or "", "owner_id": r[4] or "",
             "description": r[5] or "", "agent_type": r[6] or ""} for r in rows]


def serial_pr_release_allowed() -> bool:
    from src.domains.runtime.engine.serial_pr_guard import serial_pr_release_on_timeout
    return serial_pr_release_on_timeout()


def _serial_pr_waiting_coding_issues(cutoff_str: str, limit: int) -> list:
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT repo_key, issue_id, MIN(created_at) FROM events "
                "WHERE event_type='a2a_event' AND agent_type='coding' "
                "AND issue_id LIKE '#%' AND issue_id != '#0' "
                "AND issue_id NOT LIKE '#pr_%' "
                "AND status IN ('dispatched','running','blocked','pending_self_report') "
                "AND created_at >= ? "
                "GROUP BY repo_key, issue_id ORDER BY MIN(created_at) ASC LIMIT ?",
                (cutoff_str, max(1, int(limit))))
            return [tuple(r) for r in (c.fetchall() or [])]
    except Exception as e:
        try:
            from src.kernel.config import log as _log
            _log.warning(f"serial_pr_block_metrics: waiting issue scan failed: {e}")
        except Exception:
            pass
        return []


def serial_pr_block_metrics(scan_limit: int | None = None) -> dict | None:
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from src.domains.runtime.engine.serial_pr_guard import (
        evaluate_serial_pr_blocks, parse_event_ts,
        serial_pr_block_threshold_seconds, serial_pr_release_on_timeout,
        serial_pr_presence_seconds, serial_pr_scan_limit,
    )
    try:
        from src.domains.runtime.event_store import _payload_pr_number
    except Exception:
        return None
    now_ts = float(time.time())
    cutoff = _dt.now(_tz.utc) - _td(seconds=serial_pr_presence_seconds())
    cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    _limit = int(scan_limit) if scan_limit else serial_pr_scan_limit()
    rows = []
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT repo_key, event_type, created_at, payload, issue_id FROM events "
                "WHERE event_type IN ('pull_request_opened','pull_request_merged',"
                "'pull_request_closed') AND created_at >= ? "
                "ORDER BY seq DESC LIMIT ?",
                (cutoff_str, max(1, _limit)))
            rows = [tuple(r) for r in (c.fetchall() or [])]
    except Exception as e:
        try:
            from src.kernel.config import log as _log
            _log.warning(f"serial_pr_block_metrics: events scan failed: {e}")
        except Exception:
            pass
        return None
    latest: dict = {}
    for repo_key, event_type, created_at, payload, issue_id in rows:
        repo = str(repo_key or "").strip()
        if not repo:
            continue
        try:
            _payload = payload
            if isinstance(_payload, str):
                import json as _json
                _payload = _json.loads(_payload or "{}")
            pr_num = _payload_pr_number(_payload if isinstance(_payload, dict) else {})
        except Exception:
            pr_num = ""
        if not pr_num:
            continue
        key = (repo, pr_num)
        if key in latest:
            continue
        _ts = parse_event_ts(created_at)
        _state = str(event_type or "").rsplit("_", 1)[-1]
        latest[key] = (repo, pr_num, _state, _ts, str(issue_id or "").strip())

    _wait_cutoff_ts = now_ts - serial_pr_block_threshold_seconds()
    waiting = []
    for repo_key, issue_id, first_at in _serial_pr_waiting_coding_issues(
            cutoff_str, _limit):
        _since = parse_event_ts(first_at)
        if _since is None or _since > _wait_cutoff_ts:
            continue
        waiting.append((str(repo_key or "").strip(), str(issue_id or "").strip(), _since))

    _released = _serial_pr_released_pairs_snapshot()

    return evaluate_serial_pr_blocks(
        list(latest.values()), now_ts, serial_pr_block_threshold_seconds(),
        serial_pr_release_on_timeout(), waiting_issues=waiting, released=_released)


_serial_pr_releases_ready = False


def serial_pr_manual_release(repo_key: str, pr_number: int, released_by: str = "",
                             reason: str = "") -> dict:
    """人工放行一个当前被串行门阻塞的 PR（Issue #6704）。

    仅接受当前实际处于阻塞态的 PR（防审计表被任意 pr_number 污染）；未阻塞返回
    ``pr_not_blocked``，指标查询失败返回 ``metrics_unavailable``。写一行
    ``grape_t_serial_pr_releases``（审计：谁、何时、为何放行），TTL
    （``GRAPE_SERIAL_PR_RELEASE_TTL_DAYS``，默认 30 天）内该 (repo, pr) 不再计入
    serial_pr_blocked 指标、不再阻塞后序建 PR。幂等：TTL 内重复放行不重复写；
    TTL 过期后 PR 仍 opened 会重新计阻塞，再次放行将插入新审计行。
    返回 ``{ok, already_released, blocked_before, blocked_after, released_at}``；
    命中的 firing 告警事件由 insight 侧 ``resolve_serial_pr_events`` 收口。
    """
    import uuid as _uuid

    from src.domains.runtime.engine.serial_pr_guard import serial_pr_release_ttl_seconds
    rk = str(repo_key or "").strip()
    pr = int(pr_number or 0)
    if not rk or pr <= 0:
        return {"ok": False, "reason": "bad_request"}
    before = serial_pr_block_metrics()
    if before is None:
        return {"ok": False, "reason": "metrics_unavailable"}
    before_n = int((before.get(rk) or {}).get("serial_pr_blocked") or 0)
    blocked_prs = {int(it.get("pr_number") or 0)
                   for it in (before.get(rk) or {}).get("blocked_items") or []}
    now_iso = _dt_now_iso()
    try:
        with _any_cursor(write=True) as c:
            _ensure_serial_pr_releases_table(c)
            ttl_cutoff = _dt_cutoff_iso(serial_pr_release_ttl_seconds())
            c.execute("SELECT 1 FROM grape_t_serial_pr_releases WHERE repo_key=? AND pr_number=?"
                      " AND created_at >= ? LIMIT 1", (rk, pr, ttl_cutoff))
            if c.fetchone():
                return {"ok": True, "already_released": True,
                        "blocked_before": before_n, "blocked_after": before_n,
                        "released_at": ""}
            if pr not in blocked_prs:
                return {"ok": False, "reason": "pr_not_blocked", "blocked_before": before_n}
            c.execute("INSERT INTO grape_t_serial_pr_releases"
                      " (id, repo_key, pr_number, released_by, reason, created_at)"
                      " VALUES (?,?,?,?,?,?)",
                      (_uuid.uuid4().hex, rk, pr, str(released_by or ""), str(reason or ""), now_iso))
    except Exception as _e:
        log.warning(f"serial_pr_manual_release: write failed repo={rk} pr={pr}: {_e}")
        return {"ok": False, "reason": "write_failed", "blocked_before": before_n}
    after = serial_pr_block_metrics() or {}
    after_n = int((after.get(rk) or {}).get("serial_pr_blocked") or 0)
    log.info(f"serial_pr_manual_release: repo={rk} pr={pr} by={released_by or '-'}"
             f" reason={reason or '-'} blocked {before_n} -> {after_n}")
    return {"ok": True, "already_released": False, "blocked_before": before_n,
            "blocked_after": after_n, "released_at": now_iso}


def _ensure_serial_pr_releases_table(cursor) -> None:
    """懒建放行表（存量库不跑 _create_tables）；进程内只建一次，之后纯查询。"""
    global _serial_pr_releases_ready
    if _serial_pr_releases_ready:
        return
    from src.domains.runtime.schema_ddl import _SERIAL_PR_RELEASES_DDL
    cursor.execute(_SERIAL_PR_RELEASES_DDL)
    _serial_pr_releases_ready = True


def _dt_now_iso() -> str:
    from datetime import datetime as _d, timezone as _t
    return _d.now(_t.utc).isoformat()


def _dt_cutoff_iso(seconds: float) -> str:
    from datetime import datetime as _d, timedelta as _td, timezone as _t
    return (_d.now(_t.utc) - _td(seconds=float(seconds or 0))).isoformat()


def _serial_pr_released_pairs_snapshot() -> set:
    """TTL 内的 (repo_key, pr_number) 放行集合；查不到按「无放行记录」降级并留痕。"""
    from src.domains.runtime.engine.serial_pr_guard import serial_pr_release_ttl_seconds
    try:
        with _any_cursor() as c:
            _ensure_serial_pr_releases_table(c)
            c.execute("SELECT repo_key, pr_number FROM grape_t_serial_pr_releases"
                      " WHERE created_at >= ?", (_dt_cutoff_iso(serial_pr_release_ttl_seconds()),))
            return {(str(r[0] or "").strip(), int(r[1] or 0)) for r in (c.fetchall() or [])}
    except Exception as _e:
        log.warning(f"serial_pr_released_pairs_snapshot: query failed: {_e}")
        return set()


def runtime_with_credential(runtime_id) -> tuple | None:
    from src.domains.runtime.engine.broadcast_policy import is_missing_broadcast_column_error
    with _any_cursor() as c:
        try:
            c.execute(
                "SELECT r.credential_id, rc.scope, rc.owner_id, "
                "r.broadcast_enabled, r.name FROM agent_runtimes r "
                "LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=?",
                (runtime_id,))
            return c.fetchone()
        except Exception as e:
            if not is_missing_broadcast_column_error(e):
                log.warning(f"runtime_with_credential: broadcast lookup failed "
                            f"runtime={runtime_id}: {e}")
                raise
            log.warning("runtime_with_credential: broadcast_enabled column unavailable, "
                        "fallback to legacy schema")
            c.execute(
                "SELECT r.credential_id, rc.scope, rc.owner_id FROM agent_runtimes r "
                "LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=?",
                (runtime_id,))
            row = c.fetchone()
            return (row[0], row[1], row[2], True, "") if row else None


def broadcast_enabled_value(raw) -> bool:
    from src.domains.runtime.engine.broadcast_policy import broadcast_enabled_value as _impl
    return _impl(raw)


def broadcast_member_admissible(runtime_row=None, *, runtime_id=None, name="",
                                broadcast_enabled=None) -> tuple[bool, str]:
    from src.domains.runtime.engine.broadcast_policy import broadcast_member_admissible as _impl
    return _impl(runtime_row, runtime_id=runtime_id, name=name,
                 broadcast_enabled=broadcast_enabled)


def runtime_broadcast_member_marks(runtime_ids) -> list[dict]:
    ids = sorted({int(rid) for rid in (runtime_ids or []) if rid})
    if not ids:
        return []
    from src.domains.runtime.engine.broadcast_policy import (
        broadcast_member_admissible, is_missing_broadcast_column_error,
    )
    ph = ",".join("?" for _ in ids)
    rows = []
    try:
        with _any_cursor() as c:
            c.execute(
                f"SELECT id, COALESCE(name, ''), broadcast_enabled FROM agent_runtimes "
                f"WHERE id IN ({ph})", tuple(ids))
            rows = c.fetchall() or []
    except Exception as e:
        if not is_missing_broadcast_column_error(e):
            log.warning(f"runtime_broadcast_member_marks: query failed ids={ids}: {e}")
            raise
        log.warning("runtime_broadcast_member_marks: broadcast_enabled column unavailable, "
                    "fallback to legacy schema")
        with _any_cursor() as c:
            c.execute(
                f"SELECT id, COALESCE(name, '') FROM agent_runtimes "
                f"WHERE id IN ({ph})", tuple(ids))
            rows = [(r[0], r[1], True) for r in (c.fetchall() or [])]
    out = []
    for r in rows:
        ok, reason = broadcast_member_admissible(
            runtime_id=r[0], name=r[1] or "", broadcast_enabled=r[2])
        if not ok:
            out.append({"runtime_id": int(r[0]), "name": r[1] or "",
                        "reason": "broadcast_disabled", "message": reason})
    return out


def runtime_org_id(runtime_id) -> str:
    with _any_cursor() as c:
        c.execute("SELECT COALESCE(org_id, 0) FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    _val = "" if not row else str(row[0] or "").strip()
    return "" if _val in ("", "0") else _val


def runtime_capability_match(runtime_id, tag: str) -> bool:
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                  "AND (tag=? OR tag='all') LIMIT 1", (runtime_id, tag))
        return c.fetchone() is not None


def pool_capability_snapshot(tag: str) -> tuple[int, int, bool]:
    _tag = str(tag or "").strip()
    with _any_cursor() as c:
        row = c.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()
        total = int((row[0] if row else 0) or 0)
        if total <= 0 or not _tag:
            return total, 0, False
        row = c.execute(
            "SELECT COUNT(*) FROM engine_capabilities WHERE enabled=1").fetchone()
        caps = int((row[0] if row else 0) or 0)
        if caps <= 0:
            return total, 0, False
        hit = c.execute(
            "SELECT 1 FROM engine_capabilities WHERE enabled=1 "
            "AND (tag=? OR tag='all') LIMIT 1", (_tag,)).fetchone()
    return total, caps, hit is not None


def runtime_status_healthy(runtime_id) -> tuple | None:
    with _any_cursor() as c:
        c.execute("SELECT status, healthy FROM agent_runtimes WHERE id=?", (runtime_id,))
        return c.fetchone()


def runtime_health_row(runtime_id) -> tuple | None:
    with _any_cursor() as c:
        c.execute(
            "SELECT display_name, name, credential_id, status, healthy, installed, last_seen_at "
            "FROM agent_runtimes WHERE id=?", (runtime_id,))
        return c.fetchone()


def devops_session_runtime_id(repo_key: str, agent_type: str) -> str:
    with _any_cursor() as c:
        c.execute("SELECT runtime_id FROM devops_agent_session "
                  "WHERE repo_key=? AND agent_type=?", (repo_key, agent_type))
        row = c.fetchone()
        return str(row[0]) if row and row[0] else ""





def _lock_store_state():
    from src.domains.runtime import lock_store
    return lock_store


def _run_with_lock_store(op):
    lock_store = _lock_store_state()
    try:
        return op(_any_tx)
    except Exception as exc:
        if not lock_store.is_readonly_error(exc):
            raise
        lock_store.mark_degraded(str(exc), exc.__class__.__name__)
        return op(lock_store.fallback_tx)


def _is_lock_insert_conflict(exc: BaseException) -> bool:
    import sqlite3
    if isinstance(exc, sqlite3.IntegrityError):
        return True
    if type(exc).__name__ != "IntegrityError":
        return False
    text = str(exc).lower()
    return "unique" in text or "duplicate entry" in text or "1062" in text


def _acquire_lock_via(tx_factory, lock_key: str, holder: str, ttl: int, now: int) -> bool:
    params = (lock_key, holder, now, now + ttl, now, now)
    with tx_factory() as c:
        try:
            c.execute(_any_sql("lock_insert"), params)
        except Exception as exc:
            if not _is_lock_insert_conflict(exc):
                raise
            log.debug(f"distributed lock insert conflict for {lock_key}: {exc}")
        else:
            return True

        row = c.execute(_any_sql("lock_row"), (lock_key,)).fetchone()
        if not row:
            try:
                c.execute(_any_sql("lock_insert"), params)
            except Exception as exc:
                if not _is_lock_insert_conflict(exc):
                    raise
                log.debug(f"distributed lock insert retry conflict for {lock_key}: {exc}")
                return False
            return True

        if int(row[1] or 0) < now:
            c.execute(_any_sql("lock_takeover"), (holder, now, now + ttl, now, lock_key, now))
            row2 = c.execute(_any_sql("lock_holder"), (lock_key,)).fetchone()
            return bool(row2 and row2[0] == holder)
        return False


def acquire_distributed_lock(lock_key: str, holder: str, ttl: int, now: int) -> bool:
    return _run_with_lock_store(
        lambda tx: _acquire_lock_via(tx, lock_key, holder, ttl, now))


def _release_lock_via(tx_factory, lock_key: str, holder: str) -> int:
    with tx_factory() as c:
        cur = c.execute(_any_sql("lock_release"), (lock_key, holder))
        return int(getattr(cur, "rowcount", 0) or 0)


def release_distributed_lock(lock_key: str, holder: str) -> int:
    return _run_with_lock_store(lambda tx: _release_lock_via(tx, lock_key, holder))


def _renew_lock_via(tx_factory, lock_key: str, holder: str, ttl: int, now: int) -> bool:
    with tx_factory() as c:
        c.execute(_any_sql("lock_renew"), (now + ttl, now, lock_key, holder))
        row = c.execute(_any_sql("lock_holder"), (lock_key,)).fetchone()
        return bool(row and row[0] == holder)


def renew_distributed_lock(lock_key: str, holder: str, ttl: int, now: int) -> bool:
    return _run_with_lock_store(
        lambda tx: _renew_lock_via(tx, lock_key, holder, ttl, now))


def _cleanup_locks_via(tx_factory, now: int, holder: str) -> int:
    with tx_factory() as c:
        cur = c.execute(_any_sql("lock_cleanup"), (now, holder))
        return int(getattr(cur, "rowcount", 0) or 0)


def cleanup_expired_distributed_locks(now: int, holder: str) -> int:
    return _run_with_lock_store(
        lambda tx: _cleanup_locks_via(tx, now, holder))


def distributed_lock_store_state() -> dict:
    return _lock_store_state().degraded_state()


def lock_lease_status_any(lock_key: str) -> tuple | None:
    return read_one_any("lock_row", (lock_key,))




def task_status_counts_by_created_any(start_iso: str, end_iso: str) -> list[tuple]:
    return read_all_any("rollup_task_counts_by_created", (start_iso, end_iso))


def task_status_counts_by_completed_any(start_iso: str, end_iso: str) -> list[tuple]:
    return read_all_any("rollup_task_counts_by_completed", (start_iso, end_iso))


def task_timeout_counts_by_repo_any(start_iso: str, end_iso: str, signature: str) -> list[tuple]:
    sig = (signature or "").strip()
    if not sig:
        return []
    like = f"%{sig}%"
    return read_all_any("rollup_task_timeout_counts", (start_iso, end_iso, like, like))


def task_timing_rows_any(start_iso: str, end_iso: str) -> list[tuple]:
    return read_all_any("rollup_task_timing_rows", (start_iso, end_iso))


def _table_has_column(c, table: str, column: str) -> bool:
    cur = c.execute(f"SELECT * FROM {table} LIMIT 0")
    return column in [str(d[0]) for d in ((cur if hasattr(cur, "description") else c).description or [])]


def runtime_heartbeat_alive_any(runtime_id) -> bool:
    rid = int(runtime_id or 0)
    if rid <= 0:
        return False
    try:
        row = read_one_any("runtime_last_seen_online", (rid,))
    except Exception as e:
        log.warning(f"runtime_heartbeat_alive_any: lookup failed id={rid}: {e}")
        return False
    if not row or not row[0]:
        return False
    from src.domains.runtime.engine.health import parse_dt
    from src.domains.runtime.engine.engine_select import _RUNTIME_STALE_SECONDS
    ts = parse_dt(row[0])
    if ts is None:
        return False
    return time.time() - ts <= _RUNTIME_STALE_SECONDS


def runtime_model_name_any(runtime_id) -> str:
    rid = int(runtime_id or 0)
    if rid <= 0:
        return ""
    with _any_cursor() as c:
        try:
            has_col = _table_has_column(c, "agent_runtimes", "model_name")
        except Exception as e:
            log.debug(f"agent_runtimes column probe skipped id={rid}: {e}")
            return ""
        if not has_col:
            log.debug(f"agent_runtimes.model_name absent; config fallback skipped id={rid}")
            return ""
        c.execute(_any_sql("agent_runtimes_model_name"), (rid,))
        row = c.fetchone()
    if not row:
        return ""
    val = row.get("model_name") if isinstance(row, dict) else row[0]
    return str(val or "").strip()


def event_cascade_counts_by_repo_any(start_iso: str, end_iso: str) -> list[tuple]:
    with _any_cursor() as c:
        if not _table_has_column(c, "events", "report_missing"):
            log.debug("events.report_missing absent; cascade compensation metric skipped")
            return []
        c.execute(_any_sql("rollup_event_cascade_counts"), (start_iso, end_iso))
        return list(c.fetchall() or [])


def online_credential_count_any(since_iso: str) -> int:
    row = read_one_any("rollup_online_credentials", (since_iso,))
    return int((row or [0])[0] or 0)



def health_task_rows_total() -> int:
    row = read_one_any("health_task_rows_total")
    return int((row or [0])[0] or 0)


def health_task_status_counts() -> list[tuple]:
    return [tuple(r) for r in read_all_any("health_task_status_counts")]


def health_task_inflight_count() -> int:
    row = read_one_any("health_task_inflight_count")
    return int((row or [0])[0] or 0)


def health_runtime_rows() -> list[tuple]:
    return [tuple(r) for r in read_all_any("health_runtime_rows")]





def _sampler_source_counts(rows) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows or []:
        out[r[0] or "unknown"] = int(r[1] or 0)
    return out


def task_sampler_snapshot_any(stuck_cutoff: str,
                              progress_cutoff: str = "") -> dict[str, Any]:
    """采样取数不持进程 db_lock（`hold_process_lock=False` 锁外只读游标）。

    observability 层已有 8s TTL 缓存快照（缓存优先），本函数保持无状态纯取数。
    MySQL 采样会话在 best-effort 下压低 `lock_wait_timeout=5`，让 DDL 排他 MDL 挂起时
    采样 SELECT 在 5s 内快速失败而非无限等；借出的连接借前读旧值、归还前 finally 恢复，
    读旧值失败则整个 SET 跳过，会话已有更严值（<=5s）不放宽。
    """
    if not progress_cutoff:
        progress_cutoff = stuck_cutoff
    snapshot: dict[str, Any] = {"queued": {}, "running": {}, "stuck": {}, "runtimes": []}
    plan = (("queued", "obs_sampler_task_queued"),
            ("running", "obs_sampler_task_running"))
    with _any_cursor(hold_process_lock=False) as c:
        prev_lwt = None
        lwt_applied = False
        try:
            from src.kernel.session_manager import _is_mysql_backend
            if _is_mysql_backend():
                try:
                    _row = c.execute("SELECT @@SESSION.lock_wait_timeout").fetchone()
                    prev_lwt = int(_row[0]) if _row and _row[0] is not None else None
                except Exception as _e:
                    log.debug(f"sampler lock_wait_timeout prev read skipped: {_e}")
                if prev_lwt is not None and prev_lwt > 5:
                    c.execute("SET SESSION lock_wait_timeout=5")
                    lwt_applied = True
        except Exception as _e:
            log.debug(f"sampler lock_wait_timeout bound skipped: {_e}")
        try:
            for key, name in plan:
                try:
                    c.execute(_any_sql(name))
                    snapshot[key] = _sampler_source_counts(c.fetchall())
                except Exception as e:
                    log.debug(f"obs sampler query {name} skipped: {e}")
            try:
                c.execute(_any_sql("obs_sampler_task_stuck_candidates"))
                candidates = [tuple(r) for r in (c.fetchall() or [])]
                c.execute(_any_sql("obs_sampler_task_stuck_messages"))
                progress = _last_progress_map(c.fetchall() or [])
                counts: dict[str, int] = {}
                for src0, tid, started_at in candidates:
                    if _task_stuck_dual_bound(started_at, progress.get(str(tid)),
                                              stuck_cutoff, progress_cutoff):
                        name = src0 or "unknown"
                        counts[name] = counts.get(name, 0) + 1
                snapshot["stuck"] = counts
            except Exception as e:
                log.debug(f"obs sampler query obs_sampler_task_stuck skipped: {e}")
            try:
                c.execute(_any_sql("health_runtime_rows"))
                snapshot["runtimes"] = [tuple(r) for r in (c.fetchall() or [])]
            except Exception as e:
                log.debug(f"obs sampler runtime rows skipped: {e}")
        finally:
            if lwt_applied:
                try:
                    c.execute(f"SET SESSION lock_wait_timeout={int(prev_lwt)}")
                except Exception as _e:
                    log.debug(f"sampler lock_wait_timeout restore skipped: {_e}")
    return snapshot




_FAILED_GAP_QUERIES: dict[str, str] = {
    "failed_gap_total": (
        "SELECT COUNT(*) FROM events WHERE status='failed' AND repo_key IN ({ph})"),
    "failed_gap_empty": (
        "SELECT COUNT(*) FROM events WHERE status='failed' AND repo_key IN ({ph}) "
        "AND (result IS NULL OR TRIM(result)='')"),
    "failed_gap_legacy": (
        "SELECT COUNT(*) FROM events WHERE status='failed' AND repo_key IN ({ph}) "
        "AND result LIKE ?"),
    "failed_gap_samples": (
        "SELECT seq, repo_key, event_type, agent_type, issue_id, result, created_at "
        "FROM events WHERE status='failed' AND repo_key IN ({ph}) "
        "AND (result IS NULL OR TRIM(result)='' OR result LIKE ?) "
        "ORDER BY seq DESC LIMIT ?"),
}

_FAILED_GAP_KEY_CHUNK = 400


def _failed_gap_sql(name: str, count: int) -> str:
    sql = _FAILED_GAP_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown failed-gap query: {name}")
    return sql.replace("{ph}", ",".join(["?"] * max(0, int(count))))


def _failed_gap_keys(repo_keys) -> list[str]:
    return [str(k) for k in (repo_keys or []) if k]


def failed_event_gap_counts_any(repo_keys, legacy_prefix: str = "[legacy]") -> dict[str, int]:
    out = {"total_failed": 0, "empty_result": 0, "legacy": 0}
    keys = _failed_gap_keys(repo_keys)
    if not keys:
        return out
    like = f"{legacy_prefix}%"
    for start in range(0, len(keys), _FAILED_GAP_KEY_CHUNK):
        part = keys[start:start + _FAILED_GAP_KEY_CHUNK]
        n = len(part)
        with _any_cursor() as c:
            c.execute(_failed_gap_sql("failed_gap_total", n), tuple(part))
            out["total_failed"] += int((c.fetchone() or [0])[0] or 0)
            c.execute(_failed_gap_sql("failed_gap_empty", n), tuple(part))
            out["empty_result"] += int((c.fetchone() or [0])[0] or 0)
            c.execute(_failed_gap_sql("failed_gap_legacy", n), tuple(part) + (like,))
            out["legacy"] += int((c.fetchone() or [0])[0] or 0)
    return out


def failed_event_gap_samples_any(repo_keys, legacy_prefix: str = "[legacy]",
                                 limit: int = 20) -> list[tuple]:
    lim = int(limit or 0)
    keys = _failed_gap_keys(repo_keys)
    if not keys or lim <= 0:
        return []
    like = f"{legacy_prefix}%"
    chunks = [keys[i:i + _FAILED_GAP_KEY_CHUNK]
              for i in range(0, len(keys), _FAILED_GAP_KEY_CHUNK)]
    rows: list[tuple] = []
    for part in chunks:
        with _any_cursor() as c:
            c.execute(_failed_gap_sql("failed_gap_samples", len(part)),
                      tuple(part) + (like, lim))
            rows.extend(tuple(r) for r in (c.fetchall() or []))
    if len(chunks) > 1:
        rows.sort(key=lambda r: int(r[0] or 0), reverse=True)
        rows = rows[:lim]
    return rows


_PR_LIFECYCLE_KEY_CHUNK = 400


def pr_lifecycle_rows_any(repo_keys, limit: int = 20000) -> list[tuple]:
    keys = [str(k or "").strip() for k in (repo_keys or []) if str(k or "").strip()]
    if not keys:
        return []
    lim = max(1, int(limit))
    rows: list[tuple] = []
    parts = 0
    for start in range(0, len(keys), _PR_LIFECYCLE_KEY_CHUNK):
        part = keys[start:start + _PR_LIFECYCLE_KEY_CHUNK]
        parts += 1
        with _any_cursor() as c:
            c.execute(
                "SELECT seq, repo_key, event_type, created_at, payload, issue_id FROM events "
                "WHERE event_type IN ('pull_request_opened','pull_request_updated',"
                "'pull_request_merged','pull_request_closed') "
                "AND repo_key IN (" + ",".join("?" * len(part)) + ") "
                "ORDER BY seq DESC LIMIT ?",
                tuple(part) + (lim,))
            rows.extend(tuple(r) for r in (c.fetchall() or []))
    if parts > 1:
        rows.sort(key=lambda r: int(r[0] or 0), reverse=True)
        rows = rows[:lim]
    return [(r[1], r[2], r[3], r[4], r[5]) for r in rows]



_INFLIGHT_TASK_QUERIES: dict[str, str] = {
    "inflight_task_count_by_repos": (
        "SELECT COUNT(*) FROM agent_tasks WHERE status IN ('queued','dispatched','running') "
        "AND repo_key IN ({ph})"),
}

_INFLIGHT_TASK_KEY_CHUNK = 400


def _inflight_task_sql(count: int) -> str:
    sql = _INFLIGHT_TASK_QUERIES.get("inflight_task_count_by_repos")
    if sql is None:
        raise KeyError("unknown inflight task query")
    return sql.replace("{ph}", ",".join(["?"] * max(0, int(count))))


def _inflight_repo_keys(repo_keys) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for k in (repo_keys or []):
        if not k:
            continue
        s = str(k)
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def inflight_task_count_any(repo_keys, chunk: int = _INFLIGHT_TASK_KEY_CHUNK) -> int:
    keys = _inflight_repo_keys(repo_keys)
    if not keys:
        return 0
    size = max(1, int(chunk or _INFLIGHT_TASK_KEY_CHUNK))
    total = 0
    for i in range(0, len(keys), size):
        part = keys[i:i + size]
        with _any_cursor() as c:
            c.execute(_inflight_task_sql(len(part)), tuple(part))
            total += int((c.fetchone() or [0])[0] or 0)
    return total


def event_issue_id_by_seq(repo_key: str, seq):
    with _any_cursor() as c:
        c.execute("SELECT issue_id FROM events WHERE repo_key=? AND seq=? LIMIT 1",
                  (repo_key, seq))
        return c.fetchone()


_DEFAULT_CAPACITY_STALE_SECONDS = 90
_DEFAULT_CAPACITY_CPU_GATE = 80.0
_DEFAULT_PENDING_SLOT_WINDOW_SECONDS = 1800
_DEFAULT_HUNG_TASK_SECONDS = 1800
CAPACITY_CANDIDATE_FIELDS = (
    "runtime_id", "name", "load_avg", "spec", "mem_available_mb",
    "mem_reported_at", "last_seen_at", "org_id",
    "device_name", "cpu_percent", "credential_id", "busy_slots", "max_slots",
    "pending_self_report", "hung_slots",
)
_CAPACITY_CREDENTIAL_COLUMNS = frozenset({
    "load_avg",
    "spec",
    "mem_available_mb",
    "mem_reported_at",
    "last_seen_at",
})
_DEFAULT_CAPACITY_ORDER = (
    "CASE ar.name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END, ar.id ASC"
)


def _new_capacity_candidate(*values):
    from collections import namedtuple

    candidate = namedtuple("CapacityCandidate", CAPACITY_CANDIDATE_FIELDS)
    return candidate(*values)


def _freshest_ts(*raw_values) -> float | None:
    stamps = [ts for ts in (_parse_iso_ts(raw) for raw in raw_values) if ts is not None]
    return max(stamps) if stamps else None


def _capacity_env_seconds(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except (TypeError, ValueError):
            log.debug("invalid %s: %r", name, raw)
    return default


def _capacity_stale_seconds() -> int:
    return _capacity_env_seconds("RUNTIME_CAPACITY_STALE_SECONDS",
                                 _DEFAULT_CAPACITY_STALE_SECONDS)


def _pending_slot_window_seconds() -> int:
    return _capacity_env_seconds("RUNTIME_PENDING_SELF_REPORT_WINDOW_SECONDS",
                                 _DEFAULT_PENDING_SLOT_WINDOW_SECONDS)


def _hung_task_seconds() -> int:
    return _capacity_env_seconds("RUNTIME_HUNG_TASK_SECONDS", _DEFAULT_HUNG_TASK_SECONDS)


def _capacity_gate_value(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in ("0", "off", "disabled", "false", "no"):
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else 0.0


def _cpu_gate() -> float:
    return _capacity_gate_value("RUNTIME_CPU_GATE", _DEFAULT_CAPACITY_CPU_GATE)


def _load_gate_ratio() -> float:
    return _capacity_gate_value("RUNTIME_LOAD_GATE", 1.0)


def _load1_of(load_avg) -> float | None:
    try:
        return float(str(load_avg or "").split(",")[0])
    except (TypeError, ValueError):
        return None


def _cap_row_get(row, name: str, index: int, default=None):
    if hasattr(row, name):
        return getattr(row, name)
    try:
        if index < len(row):
            return row[index]
    except Exception:
        return default
    return default


def capacity_device_key(device_name, credential_id) -> str:
    name = str(device_name or "").strip()
    if name:
        return name
    try:
        cid = int(credential_id or 0)
    except (TypeError, ValueError):
        cid = 0
    return f"cred-{cid}"


def _parse_spec(spec) -> tuple[int | None, float | None]:
    import re

    match = re.match(r"^\s*(\d+)\s*C\s*(.*?)\s*$", str(spec or ""), re.IGNORECASE)
    if not match:
        return (None, None)
    cores = int(match.group(1))
    mem = match.group(2)
    mem_match = re.match(r"^(\d+(?:\.\d+)?)\s*(G|MB|M)$", mem, re.IGNORECASE)
    if not mem_match:
        return (cores, None)
    value = float(mem_match.group(1))
    unit = mem_match.group(2).upper()
    if unit == "G":
        return (cores, value)
    return (cores, value / 1024.0)


def _parse_iso_ts(raw) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        try:
            return float(text)
        except (TypeError, ValueError):
            return None


def runtime_capacity_ok(row) -> tuple[bool, str]:
    try:
        if row is None:
            return (True, "fail_open_missing")
        load_avg = _cap_row_get(row, "load_avg", 2)
        spec = _cap_row_get(row, "spec", 3)
        mem_available_mb = _cap_row_get(row, "mem_available_mb", 4)
        mem_reported_at = _cap_row_get(row, "mem_reported_at", 5)
        cpu_percent = _cap_row_get(row, "cpu_percent", 6)
        last_seen_at = _cap_row_get(row, "last_seen_at", 7)
        cores, mem_gb = _parse_spec(spec)
        metric_ts = (_parse_iso_ts(mem_reported_at) if mem_available_mb is not None
                     else _parse_iso_ts(last_seen_at))
        stale = metric_ts is None or (time.time() - metric_ts) > _capacity_stale_seconds()
        reasons: list[str] = []
        cpu_gate = _cpu_gate()
        if cpu_gate > 0 and cpu_percent not in (None, ""):
            try:
                cpu_value = float(cpu_percent)
            except (TypeError, ValueError):
                cpu_value = None
            if cpu_value is not None and cpu_value > cpu_gate:
                reasons.append(f"cpu_{cpu_value:g}_over_{cpu_gate:g}")
        load_ratio = _load_gate_ratio()
        if cores is not None and load_ratio > 0 and load_avg not in (None, ""):
            load1 = _load1_of(load_avg)
            if load1 is not None and load1 > cores * load_ratio:
                reasons.append(f"load1_{load1:g}_cores_{cores}")
        if cores is not None and mem_gb is not None and mem_available_mb is not None:
            try:
                avail = int(mem_available_mb)
            except (TypeError, ValueError):
                avail = None
            if avail is not None and avail * 10 < mem_gb * 1024:
                reasons.append(f"low_memory_avail_{avail}mb_of_{mem_gb}g")
        if stale:
            if reasons:
                return (False, "stale_overloaded_" + ";".join(reasons))
            return (True, "stale_ok_fail_open")
        if reasons:
            return (False, ";".join(reasons))
        return (True, "")
    except Exception as e:
        log.debug(f"runtime_capacity_ok guard failed: {e}, fail-open")
        return (True, "fail_open_error")


def _capacity_reason_code(reason: str) -> str:
    text = str(reason or "")
    if text.startswith("stale_overloaded"):
        return "stale_overloaded"
    if text.startswith("cpu_"):
        return "cpu_gate"
    if text.startswith("load1_"):
        return "load_gate"
    if text.startswith("low_memory"):
        return "low_memory"
    if text.startswith("device_slots_full"):
        return "device_slots_full"
    return text.split("_", 1)[0] or "unknown"


_CAPACITY_SKIP_COUNTER = None


def _capacity_skip_metric(reason_code: str) -> None:
    global _CAPACITY_SKIP_COUNTER
    try:
        from src.domains.runtime.engine import obs_counter as _obs_counter
        if _CAPACITY_SKIP_COUNTER is None:
            _CAPACITY_SKIP_COUNTER = _obs_counter.register(
                "_grape_runtime_dispatch_device_skipped_total",
                "grape_runtime_dispatch_device_skipped_total",
                "worker dispatch skipped overloaded or full devices",
                ["reason"])
        _obs_counter.increment(_CAPACITY_SKIP_COUNTER, reason=reason_code or "unknown")
    except Exception as e:
        log.debug(f"device capacity metric skipped: {type(e).__name__}: {e}")


def log_device_capacity_skip(device: str, info: dict, source: str = "") -> None:
    payload = {
        "event": "device_capacity_skip",
        "source": source,
        "device": device,
        "reason": (info or {}).get("capacity_reason") or "",
        "reason_code": (info or {}).get("capacity_reason_code") or "",
        "cpu_percent": (info or {}).get("cpu_percent"),
        "load1": (info or {}).get("load1"),
        "cores": (info or {}).get("cores"),
        "mem_available_mb": (info or {}).get("mem_available_mb"),
        "busy_slots": (info or {}).get("busy_slots"),
        "max_slots": (info or {}).get("max_slots"),
        "runtime_ids": (info or {}).get("runtime_ids") or [],
    }
    log.info("device_capacity_skip " + json.dumps(payload, ensure_ascii=False,
                                                   sort_keys=True, default=str))
    _capacity_skip_metric(str(payload.get("reason_code") or ""))


def _runtime_slot_usage(c, runtime_ids) -> dict:
    usage = {}
    ids = [int(rid) for rid in (runtime_ids or []) if rid is not None]
    if not ids:
        return usage
    from src.kernel.ddl_safety import table_columns_probe
    try:
        task_cols, task_err = table_columns_probe(c, "agent_tasks")
    except Exception:
        task_cols, task_err = set(), "probe_failed"
    if task_err or not task_cols:
        return usage
    pending_expr = "pending_since" if "pending_since" in task_cols else "NULL"
    started_expr = "started_at" if "started_at" in task_cols else "NULL"
    now = time.time()
    pending_window = _pending_slot_window_seconds()
    hung_window = _hung_task_seconds()
    for start in range(0, len(ids), 200):
        chunk = ids[start:start + 200]
        ph = ",".join("?" * len(chunk))
        try:
            c.execute(
                f"SELECT runtime_id, status, {pending_expr}, {started_expr} "
                "FROM agent_tasks "
                f"WHERE runtime_id IN ({ph}) "
                "AND status IN ('running','dispatched','pending_self_report')",
                tuple(chunk))
            rows = c.fetchall() or []
        except Exception as e:
            log.debug(f"capacity slot usage query failed: {e}")
            return usage
        for row in rows:
            rid = row[0]
            try:
                rid = int(rid or 0)
            except (TypeError, ValueError):
                continue
            slot = usage.setdefault(rid, {"task_slots": 0, "pending_self_report": 0,
                                           "hung_slots": 0})
            status = str(row[1] or "")
            pending_since = row[2] if len(row) > 2 else None
            started_at = row[3] if len(row) > 3 else None
            slot["task_slots"] += 1
            if status == "pending_self_report":
                since_ts = _parse_iso_ts(pending_since) or _parse_iso_ts(started_at)
                live = since_ts is None or (now - since_ts) < pending_window
                if live:
                    slot["pending_self_report"] += 1
                else:
                    slot["hung_slots"] += 1
            elif started_at:
                start_ts = _parse_iso_ts(started_at)
                if start_ts is not None and (now - start_ts) > hung_window:
                    slot["hung_slots"] += 1
    return usage


def _snapshot_from_capacity_rows(rows) -> dict:
    out: dict = {}
    for cand in rows or []:
        try:
            rid = int(getattr(cand, "runtime_id", 0) or 0)
        except (TypeError, ValueError):
            continue
        device = capacity_device_key(getattr(cand, "device_name", ""),
                                      getattr(cand, "credential_id", 0))
        d = out.setdefault(device, {
            "cpu_percent": None, "load1": None, "cores": None,
            "mem_available_mb": None, "mem_total_gb": None,
            "mem_reported_at": None, "updated_at": None,
            "busy_slots": 0, "max_slots": 0,
            "pending_self_report": 0, "hung_slots": 0,
            "runtime_ids": [], "members": [],
        })
        d["runtime_ids"].append(rid)
        d["members"].append(cand)
        cpu = getattr(cand, "cpu_percent", None)
        try:
            cpu_value = float(cpu) if cpu not in (None, "") else None
        except (TypeError, ValueError):
            cpu_value = None
        if cpu_value is not None and (d["cpu_percent"] is None
                                      or cpu_value > d["cpu_percent"]):
            d["cpu_percent"] = cpu_value
        load1 = _load1_of(getattr(cand, "load_avg", None))
        cores, mem_gb = _parse_spec(getattr(cand, "spec", None))
        old_ratio = ((d["load1"] / d["cores"]) if d["load1"] is not None
                     and d["cores"] else -1.0)
        new_ratio = (load1 / cores) if load1 is not None and cores else -1.0
        if new_ratio > old_ratio:
            d["load1"] = load1
            d["cores"] = cores if cores is not None else d["cores"]
        elif d["cores"] is None and cores is not None:
            d["cores"] = cores
        mem = getattr(cand, "mem_available_mb", None)
        try:
            mem_value = int(mem) if mem is not None else None
        except (TypeError, ValueError):
            mem_value = None
        if mem_value is not None and (d["mem_available_mb"] is None
                                      or mem_value < d["mem_available_mb"]):
            d["mem_available_mb"] = mem_value
            d["mem_total_gb"] = mem_gb
        elif d["mem_total_gb"] is None and mem_gb is not None:
            d["mem_total_gb"] = mem_gb
        try:
            d["busy_slots"] += max(0, int(getattr(cand, "busy_slots", 0) or 0))
            d["max_slots"] += max(0, int(getattr(cand, "max_slots", 0) or 0))
            d["pending_self_report"] += max(
                0, int(getattr(cand, "pending_self_report", 0) or 0))
            d["hung_slots"] += max(0, int(getattr(cand, "hung_slots", 0) or 0))
        except (TypeError, ValueError) as _ve:
            log.debug(f"device capacity slot aggregate skipped: {_ve}")
        raw_at = getattr(cand, "mem_reported_at", None)
        raw_seen = getattr(cand, "last_seen_at", None)
        ts = _parse_iso_ts(raw_at)
        old_ts = _parse_iso_ts(d["mem_reported_at"])
        if ts is not None and (old_ts is None or ts > old_ts):
            d["mem_reported_at"] = raw_at
        updated = _freshest_ts(raw_at, raw_seen)
        old_updated = _parse_iso_ts(d["updated_at"])
        if updated is not None and (old_updated is None or updated > old_updated):
            d["updated_at"] = max(
                [raw for raw in (raw_at, raw_seen)
                 if _parse_iso_ts(raw) is not None],
                key=_parse_iso_ts)
    for device, d in out.items():
        members = d.pop("members", [])
        ok = True
        reason = ""
        stale_reason = ""
        for member in members:
            member_ok, member_reason = runtime_capacity_ok(member)
            if not member_ok:
                ok = False
                reason = member_reason
                break
            if member_reason and not stale_reason:
                stale_reason = member_reason
        if ok and stale_reason:
            reason = stale_reason
        if ok and d["max_slots"] > 0 and d["busy_slots"] >= d["max_slots"]:
            ok = False
            reason = f"device_slots_full_{d['busy_slots']}_{d['max_slots']}"
        d["capacity_ok"] = ok
        d["capacity_reason"] = reason
        d["capacity_reason_code"] = _capacity_reason_code(reason)
        d["stale"] = bool(reason.startswith("stale"))
        d["busy_device_slots"] = d["busy_slots"]
        d["max_device_slots"] = d["max_slots"]
    return out


def device_capacity_snapshot(cursor=None) -> dict:
    try:
        if cursor is None:
            with _any_cursor() as c:
                rows = capacity_candidate_rows(c, "ar.status='online' AND ar.healthy=1", ())
        else:
            rows = capacity_candidate_rows(cursor, "ar.status='online' AND ar.healthy=1", ())
    except Exception as e:
        log.debug(f"device_capacity_snapshot failed: {e}")
        return {}
    return _snapshot_from_capacity_rows(rows)


def device_capacity_verdicts_from_rows(rows) -> dict:
    return _snapshot_from_capacity_rows(rows)


def runtime_device_verdict(runtime_id) -> tuple[bool, str]:
    try:
        with _any_cursor() as c:
            row = c.execute(
                "SELECT COALESCE(rc.device_name,''), COALESCE(ar.credential_id,0) "
                "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc "
                "ON rc.id=ar.credential_id WHERE ar.id=?",
                (int(runtime_id),)).fetchone()
            if not row:
                return (True, "")
            key = capacity_device_key(row[0], row[1])
            rows = capacity_candidate_rows(c, "ar.status='online' AND ar.healthy=1", ())
            snapshot = _snapshot_from_capacity_rows(rows)
        info = snapshot.get(key)
        if info is None:
            return (True, "device_absent")
        return (bool(info.get("capacity_ok", True)), str(info.get("capacity_reason") or ""))
    except Exception as e:
        log.debug(f"runtime_device_verdict failed runtime={runtime_id}: {e}")
        return (True, "fail_open_error")


def _device_row(conn_cursor_or_db, device: str, rid: int):
    try:
        cur = (conn_cursor_or_db.cursor() if hasattr(conn_cursor_or_db, "cursor")
               else conn_cursor_or_db)
        rows = capacity_candidate_rows(cur, "ar.status='online' AND ar.healthy=1", ())
    except Exception:
        return None
    members = [row for row in rows or []
               if capacity_device_key(getattr(row, "device_name", ""),
                                      getattr(row, "credential_id", 0))
               == str(device or "").strip()]
    if not members:
        return None
    selected = members[0]
    stale_candidate = None
    for row in members:
        ok, reason = runtime_capacity_ok(row)
        if not ok:
            selected = row
            break
        if reason and stale_candidate is None:
            stale_candidate = row
    else:
        if stale_candidate is not None:
            selected = stale_candidate
    return selected


def capacity_candidate_rows(c, where_sql: str, params: tuple, order_sql: str | None = None):
    from src.kernel.ddl_safety import table_columns_probe

    order = order_sql or _DEFAULT_CAPACITY_ORDER
    cols, err = table_columns_probe(c, "runtime_credentials")
    if not err and _CAPACITY_CREDENTIAL_COLUMNS <= cols:
        ar_cols, ar_err = table_columns_probe(c, "agent_runtimes")
        if ar_err:
            ar_cols = set()

        def rc_expr(name, default):
            return f"COALESCE(rc.{name}, {default})" if name in cols else default

        def ar_expr(name, default):
            return f"COALESCE(ar.{name}, {default})" if name in ar_cols else default

        select = (
            "SELECT ar.id, ar.name, "
            + rc_expr("load_avg", "''") + ", " + rc_expr("spec", "''") + ", "
            + rc_expr("mem_available_mb", "NULL") + ", "
            + rc_expr("mem_reported_at", "NULL") + ", "
            + rc_expr("last_seen_at", "NULL") + ", " + ar_expr("org_id", "0") + ", "
            + rc_expr("device_name", "''") + ", " + rc_expr("cpu_percent", "0") + ", "
            + ar_expr("credential_id", "0") + ", " + ar_expr("busy_slots", "0") + ", "
            + ar_expr("max_concurrent", "0") + ", " + ar_expr("last_seen_at", "NULL") + ", "
            + rc_expr("worker_max_concurrent", "0")
            + " FROM agent_runtimes ar"
            " LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id"
            + f" WHERE {where_sql} ORDER BY {order}"
        )
        c.execute(select, params)
        raw_rows = list(c.fetchall() or [])
        usage = _runtime_slot_usage(c, [row[0] for row in raw_rows])
        rows = []
        for row in raw_rows:
            seen_ts = None
            raw_seen = (row[13], row[6])
            if _freshest_ts(*raw_seen) is not None:
                seen_ts = max(
                    (raw for raw in raw_seen if _parse_iso_ts(raw) is not None),
                    key=_parse_iso_ts,
                )
            rid = row[0]
            slot = usage.get(int(rid or 0), {})
            try:
                reported_busy = max(0, int(row[11] or 0))
            except (TypeError, ValueError):
                reported_busy = 0
            task_slots = max(0, int(slot.get("task_slots") or 0))
            busy_slots = max(reported_busy, task_slots)
            try:
                max_slots = max(0, int(row[12] or 0), int(row[14] or 0))
            except (TypeError, ValueError):
                max_slots = 0
            rows.append(_new_capacity_candidate(
                rid, row[1], row[2], row[3], row[4], row[5], seen_ts, row[7],
                row[8], row[9], row[10], busy_slots, max_slots,
                max(0, int(slot.get("pending_self_report") or 0)),
                max(0, int(slot.get("hung_slots") or 0)),
            ))
        return rows
    if err:
        log.debug(f"capacity_candidate_rows probe degraded: {err}")
    c.execute(
        f"SELECT ar.id, ar.name, ar.org_id, ar.last_seen_at FROM agent_runtimes ar"
        f" WHERE {where_sql} ORDER BY {order}", params)
    return [_new_capacity_candidate(row[0], row[1], None, None, None, None, row[3], row[2],
                                    "", None, 0, 0, 0, 0, 0)
            for row in (c.fetchall() or [])]


def first_online_runtime(include_capacity_busy: bool = False):
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine

    excl = " AND ar.credential_id<>0" if disable_recognize_local_engine() else ""
    with _any_cursor() as c:
        rows = capacity_candidate_rows(c, f"ar.status='online' AND ar.healthy=1{excl}", ())
    if include_capacity_busy:
        if rows:
            return (rows[0].runtime_id, rows[0].name)
        return None
    snapshot = _snapshot_from_capacity_rows(rows)
    skipped_devices = set()
    for row in rows or []:
        device = capacity_device_key(getattr(row, "device_name", ""),
                                      getattr(row, "credential_id", 0))
        info = snapshot.get(device)
        if info and info.get("capacity_ok"):
            return (row.runtime_id, row.name)
        if device not in skipped_devices:
            skipped_devices.add(device)
            log_device_capacity_skip(device, info or {"capacity_reason":
                                                      "engine_capacity_fail"}, "first_online_runtime")
    return None


def terminal_task_statuses() -> tuple[str, ...]:
    from src.kernel.task_states import TERMINAL_TASK_STATUSES
    return tuple(TERMINAL_TASK_STATUSES)


def task_status_by_id(task_id: str) -> str:
    if not task_id:
        return ""
    try:
        with _any_cursor() as c:
            c.execute("SELECT status FROM agent_tasks WHERE id=? LIMIT 1", (task_id,))
            row = c.fetchone()
        return str(row[0] or "") if row else ""
    except Exception as e:
        log.warning(f"task_status_by_id failed id={task_id}: {e}")
        return ""



def mark_cloud_sandboxes_orphaned_by_provider(provider_id) -> int:
    with _any_cursor(write=True) as c:
        c.execute(
            "UPDATE grape_t_cloud_sandboxes SET state='orphaned', provider_id=0 "
            "WHERE provider_id=?",
            (provider_id,))
        return int(c.rowcount or 0)



SQL_CREDENTIAL_UID_BY_ID = "SELECT credential_uid FROM runtime_credentials WHERE id=?"
SQL_CREDENTIAL_SET_UID = "UPDATE runtime_credentials SET credential_uid=? WHERE id=?"
SQL_CREDENTIAL_ID_UID_PAIRS = "SELECT id, credential_uid FROM runtime_credentials"


def credential_uid_by_id(cursor: Any, credential_id: int) -> str:
    row = cursor.execute(SQL_CREDENTIAL_UID_BY_ID, (credential_id,)).fetchone()
    return (row[0] or "") if row else ""


def set_credential_uid(cursor: Any, credential_id: int, uid: str) -> None:
    cursor.execute(SQL_CREDENTIAL_SET_UID, (uid, credential_id))


def credential_id_uid_pairs(cursor: Any) -> list[tuple]:
    return cursor.execute(SQL_CREDENTIAL_ID_UID_PAIRS, ()).fetchall()


_ENGINE_UID_REF_TABLES = (
    ("agent_type_runtime_pool", "pool_rows"),
    ("engine_capabilities", "capability_rows"),
    ("agent_tasks", "task_rows"),
    ("task_messages", "task_message_rows"),
    ("devops_agent_session", "devops_sessions"),
    ("chat_agent_session", "chat_sessions"),
)


def ensure_credential_uid(credential_id: int, cursor: Any = None) -> str:
    from src.kernel.engine_uid import new_credential_uid

    def _ensure(c) -> str:
        existing = credential_uid_by_id(c, credential_id)
        if existing:
            return existing
        uid = new_credential_uid()
        set_credential_uid(c, credential_id, uid)
        return uid

    try:
        if cursor is not None:
            return _ensure(cursor)
        with db_registry.cursor("runtime") as c:
            return _ensure(c)
    except Exception:
        return ""


def rebase_engine_uid_references(cursor: Any, old_uid: str, new_uid: str) -> dict:
    report = {"engines_rebased": 0, "pool_rows": 0, "capability_rows": 0,
              "task_rows": 0, "task_message_rows": 0,
              "devops_sessions": 0, "chat_sessions": 0}
    old_uid = (old_uid or "").strip()
    new_uid = (new_uid or "").strip()
    if not old_uid or not new_uid or old_uid == new_uid:
        return report
    try:
        report["engines_rebased"] = rename_runtime_engine_uid(old_uid, new_uid, cursor=cursor)
    except Exception as _e:
        log.warning(f"rebase_engine_uid_references agent_runtimes: {_e}")
        report["aborted"] = True
        return report
    for tbl, key in _ENGINE_UID_REF_TABLES:
        if not columns_exist(cursor, tbl, ("engine_uid",)):
            continue
        try:
            report[key] = cursor.execute(
                f"UPDATE {tbl} SET engine_uid=? WHERE engine_uid=?",
                (new_uid, old_uid)).rowcount
        except Exception as _e:
            log.warning(f"rebase_engine_uid_references {tbl}: {_e}")
    log.info("Issue #868 uid锚定改绑报告: " + json.dumps(report, ensure_ascii=False))
    return report


def timeout_fail_signature() -> str:
    from src.domains.runtime.engine.task_timeout import TIMEOUT_FAIL_SIGNATURE as _sig

    return _sig


def require_credential(request: Request) -> int:
    from src.domains.runtime.routes.runtime import _require_credential as _impl

    return _impl(request)


def exec_agent_task(exec_id, agent_task_id: str = "", started_at: str = "",
                    created_at: str = "") -> dict | None:
    from src.domains.runtime.engine.scheduler import _get_exec_agent_task as _impl
    from src.kernel.db_registry import cursor_for as _cursor_for

    with _cursor_for("runtime") as cur:
        row = _impl(cur, exec_id, agent_task_id, started_at, created_at)
        if not row:
            return None
        cols = [d[0] for d in (cur.description or [])]
    return dict(zip(cols, row)) if cols else None

from src.domains.runtime.im.devstage_client import (
    DevStageError as DevStageError,
    _request as devstage_request,
    _resolve_base_url as devstage_base_url,
    list_environments as devstage_list_environments,
    create_environment as devstage_create_environment,
    start_environment as devstage_start_environment,
    stop_environment as devstage_stop_environment,
    delete_environment as devstage_delete_environment,
    list_specs as devstage_list_specs,
)

from src.domains.runtime.engine import takeover as _takeover_impl

TakeoverError = _takeover_impl.TakeoverError


def takeover_active_status() -> str:
    return _takeover_impl.ST_ACTIVE


def now_iso() -> str:
    return _takeover_impl._now_iso()


def same_user(sess_user_id, user: dict) -> bool:
    return _takeover_impl._same_user(sess_user_id, user)
abort_takeover = _takeover_impl.abort_takeover
append_takeover_messages = _takeover_impl.append_takeover_messages
attach_client_session = _takeover_impl.attach_client_session
finish_takeover = _takeover_impl.finish_takeover
get_session = _takeover_impl.get_session
list_takeovers = _takeover_impl.list_takeovers
renew_takeover_session = _takeover_impl.renew_takeover_session
request_finish = _takeover_impl.request_finish
start_takeover = _takeover_impl.start_takeover
skipped_dispatch_count = _takeover_impl.skipped_dispatch_count
skipped_dispatch_counts = _takeover_impl.skipped_dispatch_counts
skipped_dispatch_message = _takeover_impl.skipped_dispatch_message
renew_takeover_lease = _takeover_impl.renew_takeover_lease
assert_run_generation = _takeover_impl.assert_run_generation



def canonical_engine(engine_name: str | None) -> str:
    from src.domains.runtime.engine.instances import canonical_engine as _impl

    return _impl(engine_name)


def usage_retry_engine(engine_name: str | None) -> bool:
    from src.domains.runtime.engine.instances import usage_retry_engine as _impl

    return _impl(engine_name)


def to_display(name: str) -> str:
    from src.domains.runtime.engine.instances import to_display as _impl

    return _impl(name)


def engine_mounts_to_credential(credential_id, host_name: str | None,
                                cred_device_name: str | None) -> bool:
    from src.domains.runtime.engine.instances import engine_mounts_to_credential as _impl

    return _impl(credential_id, host_name, cred_device_name)


def instance_name(engine_type: str, device_name: str, credential_id) -> str:
    from src.domains.runtime.engine.instances import instance_name as _impl

    return _impl(engine_type, device_name, credential_id)


def derive_install_reason_code(reason) -> str:
    from src.domains.contracts.local.runtime_local import derive_install_reason_code as _derive
    return _derive(reason)


def derive_install_state(installed) -> str:
    if installed is None:
        return "installed"
    try:
        return "missing" if not int(installed) else "installed"
    except (TypeError, ValueError):
        return "installed"


def resolve_instance_id(engine_name: str, scope: str | None = None) -> int | None:
    from src.domains.runtime.engine.instances import resolve_instance_id as _impl

    return _impl(engine_name, scope)


def scope_of_runtime(rid: int) -> str | None:
    from src.domains.runtime.engine.instances import scope_of_runtime as _impl

    return _impl(rid)


def known_agent_roles() -> set[str]:
    from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES as _roles

    return set(_roles)


def node_agent_role(node) -> str:
    from src.domains.runtime.engine.engine_select import node_agent_role as _impl

    return _impl(node)


def node_matches_agent_role(node, role) -> bool:
    from src.domains.runtime.engine.engine_select import node_matches_agent_role as _impl

    return _impl(node, role)


def precheck_scene(scene_id: str, repo_key: str = "", user: dict | None = None,
                   explicit: bool = True,
                   skip_terminal_sre: bool = False) -> dict:
    from src.domains.runtime.scene_precheck import precheck_scene as _impl

    return _impl(scene_id, repo_key, user=user, explicit=explicit,
                 skip_terminal_sre=skip_terminal_sre)


def selector_candidate_engines(selector: dict, agent_type: str, repo_key: str = "",
                               user_id: int = 0) -> tuple:
    from src.domains.runtime.engine.engine_select import selector_candidate_engines as _impl

    return _impl(selector, agent_type, repo_key, user_id)


def validate_selector_tags(tags, scene_values=None) -> str:
    from src.domains.runtime.engine.engine_select import validate_selector_tags as _impl

    return _impl(tags, scene_values)


def load_engine_selection() -> dict:
    from src.domains.runtime.engine.engine_select import load_engine_selection as _impl

    return _impl()


def engines_by_ids(engine_ids: list[int], repo: str, cfg: dict) -> list[dict]:
    from src.domains.runtime.engine.engine_select import _engines_by_ids as _impl

    return _impl(engine_ids, repo, cfg)


def norm_repo(repo_key: str) -> str:
    from src.domains.runtime.engine.engine_select import _norm_repo as _impl

    return _impl(repo_key)


def get_scene_engine_selector(scene_id: str, agent_type: str, repo_key: str = "",
                             user_id: int = 0) -> dict | None:
    from src.domains.runtime.engine.engine_select import get_scene_engine_selector as _impl

    return _impl(scene_id, agent_type, repo_key, user_id)


def get_scene_pool_engine_ids(scene_id: str, agent_type: str, repo_key: str = "",
                              user_id: int = 0, issue_creator: str = "",
                              source_out: dict | None = None) -> str | None:
    from src.domains.runtime.engine.engine_select import get_scene_pool_engine_ids as _impl

    return _impl(scene_id, agent_type, repo_key, user_id, issue_creator, source_out)


def resolve_default_engine(repo_key: str, agent_type: str = "") -> int | None:
    from src.domains.runtime.engine.engine_select import resolve_default_engine as _impl

    return _impl(repo_key, agent_type)


def query_engines(repo_key: str, scope: str, agent_type: str = "",
                  username: str = "", user_id: int | str = 0) -> list[dict]:
    from src.domains.runtime.engine.engine_select import query_engines as _impl

    return _impl(repo_key, scope, agent_type, username, user_id)


def query_engines_batch(repo_key: str, username: str = "",
                        user_id: int | str = 0) -> dict:
    out: dict = {}
    for scope in ("global", "user", "repo", "local"):
        out[scope] = query_engines(repo_key, scope, agent_type="",
                                   username=username, user_id=user_id)
    return out


def query_engines_status(repo_key: str, scope: str, agent_type: str = "",
                         username: str = "", user_id: int | str = 0) -> dict:
    from src.domains.runtime.engine import engine_select as _es

    try:
        engines = _es.query_engines(repo_key, scope, agent_type=agent_type,
                                    username=username, user_id=user_id,
                                    _raise_on_failure=True)
        return {"engines": engines, "degraded": False, "reason": ""}
    except Exception as _exc:
        reason = "query_failed"
        try:
            db_registry.route_of("runtime")
        except db_registry.DomainUnavailable:
            reason = "runtime_domain_unavailable"
        except Exception:
            pass
        log.warning(f"query_engines_status({scope}) degraded ({reason}): {_exc}")
        return {"engines": [], "degraded": True, "reason": reason}


def cleanup_scene_engine_bindings(rid_list: list, commit: bool = True) -> int:
    from src.domains.runtime.engine.engine_select import cleanup_scene_engine_bindings as _impl

    return _impl(rid_list, commit)


def get_detached_engine_hints(scene_row_id: int = 0, runtime_ids: list | None = None,
                              repo_key: str = "") -> dict:
    from src.domains.runtime.engine.engine_select import get_detached_engine_hints as _impl

    return _impl(scene_row_id, runtime_ids, repo_key)


def explain_engine_selection(repo_key: str, agent_type: str, scene_id: str = "",
                             user_id: int = 0, issue_creator: str = "") -> dict:
    from src.domains.runtime.engine.engine_select import explain_engine_selection as _impl

    return _impl(repo_key, agent_type, scene_id, user_id, issue_creator)


def engine_health_ok(credential_id, status, healthy, installed, last_seen_at,
                     stale_seconds: int | None = None) -> bool:
    from src.domains.runtime.engine.health import engine_health_ok as _impl

    return _impl(credential_id, status, healthy, installed, last_seen_at, stale_seconds)


def engine_claimable_ok(credential_id, status, healthy, installed, last_seen_at,
                        stale_seconds: int | None = None) -> bool:
    from src.domains.runtime.engine.health import engine_claimable_ok as _impl

    return _impl(credential_id, status, healthy, installed, last_seen_at, stale_seconds)


def upgrading_claim_block_reason(status: str, last_seen_at: str | None,
                                 stale_seconds: int | None = None) -> str:
    from src.domains.runtime.engine.health import (
        upgrading_claim_block_reason as _impl)
    return _impl(status, last_seen_at, stale_seconds)


def heartbeat_live(status: str, last_seen_at: str | None,
                   stale_seconds: int | None = None) -> bool:
    """远端引擎心跳存活判定的唯一真源（供 mgmt 区分失联与健康位判否，Issue #6556）。"""
    from src.domains.runtime.engine.health import heartbeat_live as _impl

    return _impl(status, last_seen_at, stale_seconds)


def heartbeat_failure_reason(status: str, last_seen_at: str | None,
                             stale_seconds: int | None = None) -> str:
    """远端心跳失败原因码单一真源（heartbeat_lost / heartbeat_expired，Issue #6556）。"""
    from src.domains.runtime.engine.health import (
        heartbeat_failure_reason as _impl)
    return _impl(status, last_seen_at, stale_seconds)


def derive_runtime_health(status: str, last_seen_at: str | None,
                          now: float | None = None) -> str:
    from src.domains.runtime.engine.health import derive_runtime_health as _impl

    return _impl(status, last_seen_at, now)


def probe_blocks_backend(engine_name: str, probe_status: str, error: str = "") -> bool:
    from src.domains.runtime.engine.backend_capability import (
        BLOCKING_STATUSES,
        status_from_probe,
    )

    return status_from_probe(engine_name, probe_status, error) in BLOCKING_STATUSES


_engines_by_ids = engines_by_ids
_norm_repo = norm_repo




def get_platform_card(provider: str):
    from src.domains.runtime.vcs.platform_card import get_platform_card as _impl

    return _impl(provider)


def normalize_owner_type(raw_key: str) -> str:
    from src.domains.runtime.vcs.platform_card import normalize_owner_type as _impl

    return _impl(raw_key)


def list_vcs_platforms() -> list[str]:
    from src.domains.runtime.vcs.platform_card import list_vcs_platforms as _impl

    return _impl()


def platform_scheme_from_endpoints(api_base: str, download_base: str = "") -> str:
    from src.domains.runtime.vcs.platform_card import scheme_from_endpoints as _impl

    return _impl(api_base, download_base)


def default_pat_create_url(dialect: str, host: str, scheme: str = "https") -> str:
    from src.domains.runtime.vcs.platform_card import default_pat_create_url as _impl

    return _impl(dialect, host, scheme)


def platform_gates_workflow_write(provider: str) -> bool:
    from src.domains.runtime.vcs.platform_card import (
        platform_gates_workflow_write as _impl,
    )

    return _impl(provider)


def invalidate_platform_card_cache() -> None:
    from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache as _impl

    return _impl()


def invalidate_scene_cache(scene_id: str = "", repo_key: str = "") -> None:
    from src.domains.runtime.pipeline.scene_cache import (
        invalidate_scene_cache as _impl,
    )

    return _impl(scene_id, repo_key)


def build_platform_card(provider: str, raw: dict):
    from src.domains.runtime.vcs.platform_card import build_platform_card as _impl

    return _impl(provider, raw)


def card_field_overrides(submitted: dict, card) -> dict:
    from src.domains.runtime.vcs.platform_card import card_field_overrides as _impl

    return _impl(submitted, card)


def compute_card_overrides(submitted: dict, current_json: str = "") -> dict:
    from src.domains.runtime.vcs.card_overrides import CardOverrides
    from src.domains.runtime.vcs.platform_card import base_platform_card as _base

    return (CardOverrides.from_json(current_json)
            .recompute(submitted, _base)
            .prune_stale(_base)
            .by_provider)


def platform_card_overrides_meta_key() -> str:
    from src.domains.runtime.vcs.card_overrides import META_KEY

    return META_KEY


def base_platform_card(provider: str):
    from src.domains.runtime.vcs.platform_card import base_platform_card as _impl

    return _impl(provider)


def module_for(provider: str):
    from src.domains.runtime.vcs.providers import module_for as _impl

    return _impl(provider)


def pr_web_path(provider: str) -> str:
    from src.kernel.repo_key import pr_path_segment
    return pr_path_segment(provider)


def hosting_full_flow_providers() -> list[str]:
    from src.domains.runtime.vcs.providers import _MODULES as _mods

    return sorted(p for p, m in _mods.items() if getattr(m, "HOSTING_FULL_FLOW", False))


def default_vcs_provider() -> str:
    try:
        from src.domains.runtime.vcs.platform_card import _DEFAULT_CARDS_RAW as _raw

        return next(iter(_raw), "")
    except Exception:
        return ""


def native_issue_number(value):
    from src.domains.runtime.vcs.api_client import _native_issue_number as _impl

    return _impl(value)


_native_issue_number = native_issue_number


def get_storage():
    from src.domains.runtime.storage import get_storage as _impl

    return _impl()


def get_skill_storage():
    from src.domains.runtime.storage import get_skill_storage as _impl

    return _impl()


def sanitize_storage_error_text(text, limit: int = 300) -> str:
    from src.domains.runtime.storage import sanitize_error_text as _impl

    return _impl(text, limit=limit)


def storage_error_diagnostics(exc, limit: int = 300):
    from src.domains.runtime.storage import storage_error_payload as _impl

    return _impl(exc, limit=limit)


def skill_key(scope: str, owner: str, skill_name: str, version: int | None = None,
              rand8: str | None = None) -> str:
    from src.domains.runtime.storage import skill_key as _impl

    return _impl(scope, owner, skill_name, version, rand8)


def zip_cache_get(object_key: str):
    from src.domains.runtime.storage import zip_cache_get as _impl

    return _impl(object_key)


def zip_cache_get_with_hash(object_key: str):
    from src.domains.runtime.storage import zip_cache_get_with_hash as _impl

    return _impl(object_key)


def zip_cache_put(object_key: str, data: bytes, content_hash: str = "",
                  skill_id: int = 0) -> None:
    from src.domains.runtime.storage import zip_cache_put as _impl

    return _impl(object_key, data, content_hash, skill_id)


def mem_cache_invalidate(key: str) -> None:
    from src.domains.runtime.storage import mem_cache_invalidate as _impl

    return _impl(key)


def invalidate_skill_caches(object_key: str) -> None:
    from src.domains.runtime.storage import invalidate_skill_caches as _impl

    return _impl(object_key)


def get_skill_zip_bytes(object_key: str, skill_name: str = ""):
    from src.domains.runtime.storage import get_skill_zip_bytes as _impl

    return _impl(object_key, skill_name)


def skill_md_content(object_key: str, skill_name: str):
    from src.domains.runtime.storage import skill_md_content as _impl

    return _impl(object_key, skill_name)


def list_zip_sub_skills(zip_bytes: bytes, skill_name: str) -> list:
    from src.domains.runtime.storage import list_zip_sub_skills as _impl

    return _impl(zip_bytes, skill_name)


def read_zip_sub_skill(zip_bytes: bytes, skill_name: str, sub_name: str):
    from src.domains.runtime.storage import read_zip_sub_skill as _impl

    return _impl(zip_bytes, skill_name, sub_name)


def rebuild_scene_skill_ref(market_id: int, nodes: list, scene_name: str = "",
                           repo_key: str = ""):
    from src.domains.runtime.storage.scene_sync import _rebuild_scene_skill_ref as _impl

    return _impl(market_id, nodes, scene_name, repo_key)


_rebuild_scene_skill_ref = rebuild_scene_skill_ref


_LAZY_CLASS_ATTRS = {
    "PlatformCard": ("src.domains.runtime.vcs.platform_card", "PlatformCard"),
    "PlatformCardError": ("src.domains.runtime.vcs.platform_card", "PlatformCardError"),
    "VcsApiClient": ("src.domains.runtime.vcs.api_client", "VcsApiClient"),
    "UsageCollector": ("src.domains.runtime.engine.usage_collect", "UsageCollector"),
}


def __getattr__(name: str):
    target = _LAZY_CLASS_ATTRS.get(name)
    if not target:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(target[0]), target[1])




def runtime_credential_id(runtime_id: int):
    from src.domains.runtime.engine.service import runtime_credential_id as _impl

    return _impl(runtime_id)


def probe_aishell_dsh_acp(cli_path: str) -> dict:
    from src.domains.runtime.engine.agent import _probe_aishell_dsh_acp as _impl

    return _impl(cli_path)


_probe_aishell_dsh_acp = probe_aishell_dsh_acp


def probe_hermes_acp(cli_path: str) -> dict:
    from src.domains.runtime.engine.agent import _probe_hermes_acp as _impl

    return _impl(cli_path)


_probe_hermes_acp = probe_hermes_acp


def discover_backends() -> list[dict]:
    from src.domains.runtime.agents.executor import discover_backends as _impl

    return _impl()


discover_runtimes = discover_backends


def usage_payload(u: dict, engine: str = "") -> dict:
    from src.domains.runtime.engine.agent import _usage_payload as _impl

    return _impl(u, engine)


_usage_payload = usage_payload


def get_health_score(runtime_id: int, force_refresh: bool = False,
                     allow_compute: bool = True) -> dict:
    from src.domains.runtime.engine.health_scorer import get_health_score as _impl

    return _impl(runtime_id, force_refresh, allow_compute)


def read_health_score(runtime_id: int) -> dict | None:
    """runtime 健康分只读入口（Issue #6818）：读 runtime_health_scores 现值。

    无档 / 读档失败返回 None，不触发现算落表——跨域 GET 消费（insight 可观测
    读路径）一律走这里，保证请求锁内零计算零写入；现算落表只属于 runtime 域
    的后台周期 scorer 与任务终态触发。
    """
    from src.domains.runtime.engine.health_scorer import get_health_score as _impl

    return _impl(runtime_id, allow_compute=False)


def get_health_scores(runtime_ids: list[int], force_refresh: bool = False,
                      allow_compute: bool = True) -> dict[int, dict | None]:
    """批量获取多个引擎的健康度，转发 runtime.engine.health_scorer.get_health_scores。

    allow_compute=False 只读档不现算，无档返回 None；force_refresh 在只读模式下忽略。
    """
    from src.domains.runtime.engine.health_scorer import get_health_scores as _impl

    return _impl(runtime_ids, force_refresh, allow_compute)


def reset_health(runtime_id: int) -> dict | None:
    from src.domains.runtime.engine.health_scorer import reset_health as _impl

    return _impl(runtime_id)


def derive_local_runtime_health(installed: bool, healthy: bool) -> str:
    from src.domains.runtime.engine.health import derive_local_runtime_health as _impl

    return _impl(installed, healthy)


def parse_dt(s: str) -> float | None:
    from src.domains.runtime.engine.health import parse_dt as _impl

    return _impl(s)


def apply_runtime_state(c, runtime_id: int, status: str, last_seen_at: str) -> None:
    from src.domains.runtime.engine.health import apply_runtime_state as _impl

    return _impl(c, runtime_id, status, last_seen_at)


def aggregate_skill_consistency(days: int = 7) -> dict:
    from src.domains.runtime.engine.health import aggregate_skill_consistency as _impl

    return _impl(days)


def recover_engine(runtime_id: int, trigger: str = "manual", force: bool = False) -> dict:
    from src.domains.runtime.engine.recovery import recover_engine as _impl

    return _impl(runtime_id, trigger=trigger, force=force)


def engine_archive_policy() -> dict:
    from src.domains.runtime.engine.engine_select import engine_archive_policy as _impl

    return _impl()


def probe_local_engines(engines: list | None = None) -> list[dict]:
    from src.domains.runtime.engine.local_probe import probe_local_engines as _impl

    return _impl(engines)


def scan_local_skills() -> list[dict]:
    from src.domains.runtime.engine.agent import _scan_local_skills as _impl

    return _impl()


def scan_local_skills_with_detail(engine_type: str) -> list[dict]:
    from src.domains.runtime.engine.agent import _scan_local_skills_with_detail as _impl

    return _impl(engine_type)


_scan_local_skills = scan_local_skills
_scan_local_skills_with_detail = scan_local_skills_with_detail


def get_execution_mode() -> str:
    from src.domains.runtime.engine.service import get_execution_mode as _impl

    return _impl()


def set_execution_mode(mode: str):
    from src.domains.runtime.engine.service import set_execution_mode as _impl

    return _impl(mode)


def load_project_info(repo_key: str) -> tuple[dict, dict]:
    from src.domains.runtime.engine.service import load_project_info as _impl

    return _impl(repo_key)


def build_project_info_files_index(files: dict, meta: dict | None = None) -> list[dict]:
    from src.domains.runtime.project_info.builder import build_files_index as _impl

    return _impl(files, meta)


def normalize_project_info_response(files: dict, meta: dict) -> tuple[dict, dict]:
    from src.domains.runtime.project_info.builder import normalize_project_info_response as _impl

    return _impl(files, meta)


def detect_engine_model(name: str) -> str:
    from src.domains.runtime.engine.engine_model import detect_engine_model as _impl

    return _impl(name)


async def trigger_task_now(task_id: int) -> dict:
    from src.domains.runtime.engine.scheduler import trigger_task_now as _impl

    return await _impl(task_id)


def seed_official_skill_if_missing(skill_name: str, display_name: str, description: str,
                                   agent_type: str, skill_path: str) -> bool:
    from src.domains.runtime.storage.skill_sync import seed_official_skill_if_missing as _impl

    return _impl(skill_name, display_name, description, agent_type, skill_path)


async def trigger_task_now_with_params(task_id: int, params: dict | None = None) -> dict:
    from src.domains.runtime.engine.scheduler import trigger_task_now as _impl

    return await _impl(task_id, params or {})


def normalize_dedup_level(raw) -> str:
    from src.domains.runtime.engine.scheduler import normalize_dedup_level as _impl

    return _impl(raw)


def sanitize_dedup_note(raw) -> str:
    from src.domains.runtime.engine.scheduler import sanitize_dedup_note as _impl

    return _impl(raw)


def sanitize_dedup_confirmed_by(raw) -> str:
    from src.domains.runtime.engine.scheduler import sanitize_dedup_confirmed_by as _impl

    return _impl(raw)


def dedup_auto_merge_allowed(dedup_level, dedup_confirmed: bool = False) -> bool:
    from src.domains.runtime.engine.scheduler import dedup_auto_merge_allowed as _impl

    return _impl(dedup_level, dedup_confirmed)


def dedup_level_suspected() -> str:
    from src.domains.runtime.engine.scheduler import DEDUP_LEVEL_SUSPECTED

    return DEDUP_LEVEL_SUSPECTED


def columns_exist(cursor, table: str, cols: tuple) -> bool:
    from src.domains.runtime.engine.refs_reconcile import columns_exist as _impl

    return _impl(cursor, table, cols)


def session_uid_mirror_sql(tbl: str) -> str:
    from src.domains.runtime.engine.refs_reconcile import session_uid_mirror_sql as _impl

    return _impl(tbl)


def reconcile_for_caller(caller_cursor, runtime_ids: list, keep_id: int, reason: str = "",
                         commit: bool = True) -> dict:
    from src.domains.runtime.engine.refs_reconcile import reconcile_for_caller as _impl

    return _impl(caller_cursor, runtime_ids, keep_id, reason, commit=commit)


def backend_registered(name: str) -> bool:
    from src.domains.runtime.agents.executor import _BACKENDS

    return name in _BACKENDS





def im_db_connection():
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path as _path

    return _connect(_path())


def engine_mode() -> str:
    from src.domains.runtime.im.engine_wiring import engine_mode as _impl

    return _impl()


def feishu_api(app_id: str = ""):
    from src.domains.runtime.im.engine_wiring import feishu_api as _impl

    return _impl(app_id)


def get_active_installation(scope: str = "user", *, owner_user_id: str = "", repo_key: str = "",
                            channel_type: str = "", app_id: str = "") -> dict | None:
    from src.domains.runtime.im.engine_wiring import get_active_installation as _impl

    return _impl(scope, owner_user_id=owner_user_id, repo_key=repo_key,
                 channel_type=channel_type, app_id=app_id)


def sync_installation(scope: str, *, owner_user_id: str = "", repo_key: str = "",
                      app_id: str = "", app_secret: str = "", channel_type: str = "feishu",
                      extra_config: dict | None = None) -> bool:
    from src.domains.runtime.im.engine_wiring import sync_installation as _impl

    return _impl(scope, owner_user_id=owner_user_id, repo_key=repo_key, app_id=app_id,
                 app_secret=app_secret, channel_type=channel_type, extra_config=extra_config)


def revoke_installation(scope: str, *, owner_user_id: str = "", repo_key: str = "",
                        app_id: str = "", channel_type: str = "feishu") -> bool:
    from src.domains.runtime.im.engine_wiring import revoke_installation as _impl

    return _impl(scope, owner_user_id=owner_user_id, repo_key=repo_key, app_id=app_id,
                 channel_type=channel_type)


def resolve_engine():
    from src.domains.runtime.im.notify import resolve_engine as _impl

    return _impl()


def notify_stats() -> dict:
    from src.domains.runtime.im.notify import stats as _impl

    return _impl()


async def notify_user(user_id: int, kind: str, text: str, *, repo_key: str = "",
                      issue_number: int = 0, conv_id: str = "", targets=None,
                      engine=None, dedupe: bool = True) -> dict:
    from src.domains.runtime.im.notify import notify_user as _impl

    return await _impl(user_id, kind, text, repo_key=repo_key, issue_number=issue_number,
                       conv_id=conv_id, targets=targets, engine=engine, dedupe=dedupe)


def schedule_notify(user_id, kind: str, text: str, **kw) -> bool:
    from src.domains.runtime.im.notify import schedule_notify as _impl

    return bool(_impl(user_id, kind, text, **kw))


def outbox_counts() -> dict:
    from src.domains.runtime.im.outbox import counts as _impl

    return _impl()


def outbox_recent_undelivered(limit: int = 20) -> list:
    from src.domains.runtime.im.outbox import recent_undelivered as _impl

    return _impl(limit=limit)


def outbox_list_rows(status: str = "", limit: int = 50) -> list:
    from src.domains.runtime.im.outbox import list_rows as _impl

    return _impl(status=status, limit=limit)


def outbox_get_row(out_track_id: str) -> dict | None:
    from src.domains.runtime.im.outbox import get_row as _impl

    return _impl(out_track_id)


def outbox_requeue_for_retry(out_track_id: str) -> bool:
    from src.domains.runtime.im.outbox import requeue_for_retry as _impl

    return _impl(out_track_id)


def notify_pref_allow(user_id, repo_key: str = "", kind: str = "task") -> tuple[bool, str]:
    from src.domains.runtime.im import notify_pref

    return notify_pref.allow(user_id, repo_key, kind)


def notify_pref_get(user_id) -> dict:
    from src.domains.runtime.im import notify_pref

    return notify_pref.get_prefs(user_id)


def notify_pref_get_repo(user_id, repo_key: str) -> dict:
    from src.domains.runtime.im import notify_pref

    return notify_pref.get_repo_pref(user_id, repo_key)


def notify_pref_put(user_id, fields: dict, repo_key: str = "") -> dict:
    from src.domains.runtime.im import notify_pref

    return notify_pref.put_prefs(user_id, fields, repo_key)


def notify_pref_delete_repo(user_id, repo_key: str) -> bool:
    from src.domains.runtime.im import notify_pref

    return notify_pref.delete_repo_pref(user_id, repo_key)


def notify_pref_normalize_repo_key(repo_key: str) -> str:
    from src.domains.runtime.im import notify_pref

    return notify_pref.normalize_repo_key(repo_key)


def channel_health_rows() -> list:
    from src.domains.runtime.im.channel_health import health_rows as _impl

    return _impl()


def channel_recover_channel(installation_id: str, action: str, engine=None) -> dict:
    from src.domains.runtime.im.channel_health import recover_channel as _impl

    return _impl(installation_id, action, engine=engine)


def dingtalk_card_client(app_id: str, app_secret: str):
    from src.domains.runtime.im.adapters.dingtalk.cards import DingtalkCardClient as _C

    return _C(app_id, app_secret)


def new_out_track_id(seed: str = "") -> str:
    from src.domains.runtime.im.adapters.dingtalk.cards import new_out_track_id as _impl

    return _impl(seed)


def set_card_mode_file(enabled: bool) -> str:
    from src.domains.runtime.im.adapters.dingtalk.cards import set_card_mode_file as _impl

    return _impl(enabled)


def installation_fingerprint(cfg: dict) -> str:
    from src.domains.runtime.im.engine.supervisor import fingerprint as _impl

    return _impl(cfg)


def parse_card_action(event_data: dict) -> dict | None:
    from src.domains.runtime.im.feishu_async import _parse_card_action as _impl

    return _impl(event_data)


def feishu_client():
    from src.domains.runtime.im.feishu_async import FeishuAsync as _C

    return _C()


def bot_context(app_id: str = "", app_secret: str = "", bot_type: str = "chat_bot", name: str = ""):
    from src.domains.runtime.im.feishu_async import BotContext as _C

    return _C(app_id=app_id, app_secret=app_secret, bot_type=bot_type, name=name)


def set_gitcode_nickname(user_id, nickname: str) -> None:
    from src.domains.runtime.im.channel_directory import set_gitcode_nickname as _impl

    return _impl(user_id, nickname)


def get_cloud_registry() -> dict:
    from src.domains.runtime.agents.sandbox.backends import get_cloud_registry as _impl

    return _impl()


def get_adapter(platform: str):
    from src.domains.runtime.agents.sandbox.backends import get_adapter as _impl

    return _impl(platform)


def get_all_adapters() -> list:
    from src.domains.runtime.agents.sandbox.backends import get_all_adapters as _impl

    return _impl()


def get_cloud_platforms() -> list[str]:
    from src.domains.runtime.agents.sandbox.backends import get_cloud_platforms as _impl

    return _impl()


def default_registry() -> Any:
    from src.domains.runtime.agents.sandbox.backends import default_registry as _impl

    return _impl()


def engine_types() -> list[str]:
    from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY

    return list(ENGINE_REGISTRY.keys())


def has_engine_type(engine_type: str) -> bool:
    from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY

    return engine_type in ENGINE_REGISTRY


def engine_plugins_info() -> list[dict]:
    from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY

    return [
        {
            "engine_type": et,
            "display_name": et,
            "installable": bool(getattr(plugin.installer, "install_cmd", "")),
        }
        for et, plugin in sorted(ENGINE_REGISTRY.items())
    ]


def invalidate_cache(backend_name: str | None = None) -> None:
    from src.domains.runtime.agents.sandbox.whitelist import invalidate_cache as _impl

    return _impl(backend_name)


def refresh_whitelist_cache() -> None:
    from src.domains.runtime.agents.sandbox.isolation.network import _WhitelistCache

    _WhitelistCache.get().refresh()




class AuditQueryError(Exception):

    def __init__(self, reason: str, message: str, path: str = ""):
        super().__init__(message)
        self.reason = reason
        self.path = path


def readonly_sandbox_audit_events(task_id: str) -> list[dict]:
    from src.domains.runtime.agents.sandbox.bootstrap import get_readonly_sandbox_audit as _impl

    return _readonly_audit_events(_impl, task_id)


def readonly_external_api_audit_events(task_id: str) -> list[dict]:
    from src.domains.runtime.agents.sandbox.bootstrap import (
        get_readonly_external_api_audit as _impl,
    )

    return _readonly_audit_events(_impl, task_id)


def _readonly_audit_events(get_audit, task_id: str) -> list[dict]:
    from src.domains.runtime.agents.sandbox.audit import AuditLogUnreadable
    from src.domains.runtime.agents.sandbox.bootstrap import AuditPathUnpublished

    try:
        audit = get_audit()
    except (AuditPathUnpublished, OSError) as e:
        raise AuditQueryError("path_unpublished", str(e))
    try:
        return audit.get_events_by_task(task_id)
    except AuditLogUnreadable as e:
        raise AuditQueryError("log_unreadable", str(e), getattr(audit, "path", ""))


def is_plugin_mode() -> bool:
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode as _impl

    return _impl()




def cancel_issue_core(issue_id, *, user_id=None):
    from src.domains.runtime.issue_cancel import cancel_issue_core as _impl

    return _impl(issue_id, user_id=user_id)


def cancel_task(task_id) -> None:
    from src.domains.runtime.engine.service import cancel_task as _impl

    return _impl(task_id)


def cancel_direct_task(seq: int) -> bool:
    from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task as _impl

    return _impl(seq)


def run_pipeline(raw_body: bytes, headers: dict, account: str = "",
                 repo_key_override: str = "", replay: bool = False,
                 defer_rate_limited: bool = False) -> dict:
    from src.domains.runtime.pipeline.event_pipeline import run_pipeline as _impl

    return _impl(raw_body, headers, account=account,
                 repo_key_override=repo_key_override, replay=replay,
                 defer_rate_limited=defer_rate_limited)


def run_git(args: list, token: str = "", timeout: int = 900,
            scheme: str = "x_access_token"):
    from src.domains.runtime.engine.repogit import _run_git as _impl

    return _impl(args, token=token, timeout=timeout, scheme=scheme)


def clone_auth_scheme_for(repo_key: str) -> str:
    from src.domains.runtime.engine.repogit import _clone_auth_scheme_for as _impl

    return _impl(repo_key)


def storage_save_bytes(obs_key: str, data: bytes) -> bool:
    from src.domains.runtime.storage import get_storage

    storage = get_storage()
    if storage is None:
        return False
    storage.save_bytes(obs_key, data)
    return True


def storage_delete_object(obs_key: str) -> bool:
    from src.domains.runtime.storage import get_storage

    storage = get_storage()
    if storage is None:
        return False
    storage.delete_object(obs_key)
    return True


def reconcile_pipeline_progress(limit: int = 200,
                                lookback_hours: float | None = None) -> dict:
    from src.domains.runtime.engine.pipeline_reconcile import (
        reconcile_pipeline_progress as _impl,
    )

    bounded = max(1, min(int(limit or 200), 500))
    return _impl(limit=bounded, lookback_hours=lookback_hours)


def get_issue_skip_terminal_sre(repo_key: str, issue_number) -> bool:
    from src.domains.runtime.issues_center import get_issue_skip_terminal_sre as _impl

    return bool(_impl(repo_key, issue_number))


def set_issue_skip_terminal_sre(repo_key: str, issue_number, skip: bool = True) -> None:
    from src.domains.runtime.issues_center import set_issue_skip_terminal_sre as _impl

    _impl(repo_key, issue_number, bool(skip))


async def create_task_via_issue(body: dict, user: dict | None = None) -> dict:
    from src.domains.runtime.issues_center import (
        TaskCreateBody,
        create_task_via_issue as _impl,
    )

    return await _impl(TaskCreateBody(**(body or {})), user=user or {})


def post_issue_comment_public(repo_key: str, issue_number, body: str) -> bool:
    """runtime 域写口：以仓库 bot 身份在 Issue 下回帖。"""
    from src.domains.runtime.issues_center import post_issue_comment_public as _impl

    return bool(_impl(repo_key, issue_number, body))


def close_issue_vcs_public(repo_key: str, issue_number) -> bool:
    """runtime 域写口：在 VCS 侧关闭 Issue。"""
    from src.domains.runtime.issues_center import close_issue_vcs_public as _impl

    return bool(_impl(repo_key, issue_number))


def confirm_process_issue_done_public(repo_key: str, issue_number, reason: str) -> int:
    """runtime 域写口：过程单随目标 PR 终态收尾。"""
    from src.domains.runtime.issues_center import (
        confirm_process_issue_done_public as _impl,
    )

    return int(_impl(repo_key, issue_number, reason) or 0)


def finalize_org_issue_aggregation(dispatch: dict, targets: list[dict],
                                   terminal_status: str, **kwargs) -> dict:
    from src.domains.runtime.issues_center import (
        finalize_org_issue_aggregation as _impl,
    )

    return _impl(dispatch, targets, terminal_status, **kwargs)


def get_issue_task_digests(repo_key: str, issue_id: str = "",
                           agent_types: tuple = ("coding", "qa", "sre", "issue", "vod"),
                           limit: int = 3) -> list[dict]:
    from src.domains.runtime.event_store import get_issue_task_digests as _impl

    return _impl(repo_key, issue_id, agent_types=agent_types, limit=limit)


def get_latest_task_digest(repo_key: str, issue_id: str = "",
                           task_id: str = "") -> dict:
    from src.domains.runtime.event_store import get_latest_task_digest as _impl

    return _impl(repo_key, issue_id, task_id=task_id)


def update_event_status(seq: int, status: str, result: str = "",
                        exit_code: int | None = None):
    from src.domains.runtime.event_store import update_event_status as _impl

    return _impl(seq, status, result=result, exit_code=exit_code)


def trigger_org_aggregate(dispatch: dict, targets: list[dict] | None,
                          terminal_status: str) -> dict:
    from src.domains.runtime.a2a_aggregate import (
        trigger_org_aggregate as _impl,
    )

    return _impl(dispatch, targets, terminal_status)



def terminal_fields(*args, **kwargs):
    from src.domains.runtime.engine.finish_reason import terminal_fields as _impl

    return _impl(*args, **kwargs)


def terminal_text_of(value) -> str:
    from src.domains.runtime.engine.finish_reason import text_of as _impl

    return _impl(value)


def completion_mismatch(*args, **kwargs):
    from src.domains.runtime.engine.finish_reason import (
        completion_mismatch as _impl,
    )

    return _impl(*args, **kwargs)


def blocked_error_codes() -> frozenset:
    from src.domains.runtime.engine.stall_observe import (
        BLOCKED_ERROR_CODES as _impl,
    )

    return _impl



def stall_compute_progress_snapshot(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import (
        compute_progress_snapshot as _impl,
    )

    return _impl(*args, **kwargs)


def stall_evaluate(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import evaluate_stall as _impl

    return _impl(*args, **kwargs)


def stall_effective_threshold(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import (
        effective_threshold as _impl,
    )

    return _impl(*args, **kwargs)


def stall_threshold_sec(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import (
        stall_threshold_sec as _impl,
    )

    return _impl(*args, **kwargs)


def stall_observe_enabled() -> bool:
    from src.domains.runtime.engine.stall_observe import (
        stall_observe_enabled as _impl,
    )

    return _impl()


def result_looks_like_question(text) -> bool:
    from src.domains.runtime.engine.stall_observe import (
        result_looks_like_question as _impl,
    )

    return bool(_impl(text))


def dispatch_observability_notification(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import (
        dispatch_observability_notification as _impl,
    )

    return _impl(*args, **kwargs)

def machine_health_capacity_reader(specs: list) -> dict:
    out = {int(rid): None for rid, _, _ in (specs or [])}
    try:
        from src.domains.runtime.engine.sandbox_capacity import provider_id_of
    except Exception as _ie:
        log.warning(f"machine-health: capacity reader import failed: {_ie}")
        return out
    _pid_by_rid: dict[int, str] = {}
    for rid, rtype, rinfo in (specs or []):
        if str(rtype or "").strip().lower() != "cloud":
            continue
        pid = provider_id_of(rinfo)
        if pid:
            _pid_by_rid[int(rid)] = str(pid)
    if not _pid_by_rid:
        return out
    try:
        _pids = sorted(set(_pid_by_rid.values()))
        snap = {str(r.get("provider_id")): r
                for r in sandbox_provider_capacity_snapshot(_pids)}
    except Exception as _e:
        log.warning(f"machine-health: provider capacity snapshot failed: {_e}")
        return out
    _uid: dict[str, str] = {}
    try:
        from src.domains.mgmt.public import sandbox_provider_uid
        for pid in _pids:
            if snap.get(pid, {}).get("at_capacity"):
                _uid[pid] = sandbox_provider_uid(pid)
    except Exception as _ue:
        log.warning(f"machine-health: provider uid lookup failed: {_ue}")
    for rid, pid in _pid_by_rid.items():
        row = snap.get(pid)
        if not row or not row.get("at_capacity"):
            continue
        out[rid] = {
            "active": int(row.get("active") or 0),
            "max_sandboxes": int(row.get("max") or 0),
            "provider_uid": str(_uid.get(pid) or ""),
        }
    return out

def local_engine_recognition_disabled() -> bool:
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    return bool(disable_recognize_local_engine())


def local_engine_exclusion_active() -> bool:
    """A local exclusion list is active (``RUNTIME_EXCLUDE_ENGINES`` non-empty)."""
    from src.domains.runtime.engine.engine_exclude import excluded_engines
    return bool(excluded_engines())


def wechat_installation_unbound(channel_type, config) -> bool:
    from src.domains.runtime.im.adapters.wechat.credentials import (
        installation_binding_incomplete as _impl,
    )

    return _impl(channel_type, config)
def admin_bind_probe_sandbox(job_id: str, provider_id: str, template_id: str,
                             engines: list, now_iso: str) -> int:
    _eng = ""
    for e in (engines or []):
        _eng = str(e.get("engine") if isinstance(e, dict) else e or "")
        if _eng:
            break
    with _any_cursor(write=True) as c:
        c.execute("UPDATE grape_t_cloud_sandboxes SET origin_kind='probe', origin_job_id=?, "
                  "template_id=CASE WHEN template_id='' THEN ? ELSE template_id END, "
                  "engine_type=CASE WHEN engine_type='' THEN ? ELSE engine_type END, observed_at=? "
                  "WHERE ((origin_kind='probe' AND origin_job_id=?) OR task_id=?) "
                  "AND (provider_id=? OR provider_id='')",
                  (str(job_id), str(template_id), _eng, now_iso,
                   str(job_id), f"probe:{job_id}", str(provider_id)))
        return int(c.rowcount or 0)


def admin_mark_sandbox_terminal(sandbox_id: str, state: str, now_iso: str, error: str = "",
                                provider_id: str = "", terminal_reason: str = "") -> int:
    from src.kernel.ddl_safety import table_columns

    _sid = str(sandbox_id or "").strip()
    if not _sid:
        return 0
    with _any_cursor(write=True) as c:
        _cols = {str(x) for x in table_columns(c, "grape_t_cloud_sandboxes")}
        _sets = ["state=?", "last_error=?"]
        _params: list = [str(state), str(error)[:500]]
        if "terminal_reason" in _cols:
            _sets.append("terminal_reason=?")
            _params.append(str(terminal_reason or state)[:32])
        for _col in ("observed_at", "last_refresh_at", "tombstone_at"):
            if _col in _cols:
                _sets.append(f"{_col}=?")
                _params.append(now_iso)
        if "desired_state" in _cols:
            _sets.append("desired_state=?")
            _params.append(str(state))
        if "generation" in _cols:
            _sets.append("generation=COALESCE(generation,0)+1")
        if "updated_at" in _cols:
            _sets.append("updated_at=?")
            _params.append(now_iso)
        _params.extend([_sid, str(provider_id or "")])
        c.execute(
            "UPDATE grape_t_cloud_sandboxes SET " + ", ".join(_sets) +
            " WHERE sandbox_id=? AND state IN ('creating','running','kill_failed') "
            "AND (provider_id=? OR provider_id='')", tuple(_params))
        return int(c.rowcount or 0)


def evict_probe_job_context(job_id: str) -> None:
    from src.domains.runtime.routes.runtime import _evict_probe_job_context as _impl

    _impl(str(job_id))


def admin_record_probe_sandbox(job_id: str, provider_id: str, sandbox_id: str,
                                template_ref: str, now_iso: str) -> int:
    _sid = str(sandbox_id or "").strip()
    if not _sid:
        return 0
    from src.kernel.sandbox_uid import new_row_uid
    with _any_cursor(write=True) as c:
        c.execute("SELECT id FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (_sid,))
        row = c.fetchone()
        if row:
            c.execute("UPDATE grape_t_cloud_sandboxes SET origin_kind='probe', "
                      "origin_job_id=?, provider_id=?, template_id=CASE WHEN template_id='' "
                      "THEN ? ELSE template_id END, observed_at=? WHERE sandbox_id=?",
                      (str(job_id), str(provider_id), str(template_ref), now_iso, _sid))
            return int(c.rowcount or 0)
        c.execute(
            "INSERT INTO grape_t_cloud_sandboxes "
            "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, "
            "last_refresh_at, agent_installed, task_id, created_by, template_id, template_name, "
            "engine_type, last_error, desired_state, observed_at, worker_id, generation, "
            "origin_kind, origin_job_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_row_uid(), "", "", _sid, "", str(provider_id), "killed", now_iso, now_iso,
             0, "", 0, str(template_ref), "", "", "", "killed", now_iso, "", 1,
             "probe", str(job_id)))
        return int(c.rowcount or 0)


_CAPABILITY_PERSIST_LOCK = threading.Lock()
_CAPABILITY_PERSIST_SEEN: dict[int, tuple[tuple[str, ...], str, float]] = {}


def persist_worker_capabilities(credential_id: int, capabilities,
                                worker_version: str = "") -> bool:
    cid = int(credential_id or 0)
    if cid <= 0:
        return False
    from src.kernel.worker_job_contract import (
        normalize_capabilities,
        worker_heartbeat_seconds,
    )

    caps = normalize_capabilities(capabilities)
    key = (tuple(caps["job_types"]), str(worker_version or "").strip()[:64])
    interval = max(15.0, float(worker_heartbeat_seconds()) / 2.0)
    now = time.monotonic()
    with _CAPABILITY_PERSIST_LOCK:
        prev = _CAPABILITY_PERSIST_SEEN.get(cid)
        if prev and prev[0] == key and (now - prev[1]) < interval:
            return False
        _CAPABILITY_PERSIST_SEEN[cid] = (key, now)
    try:
        from src.domains.mgmt.public import update_sandbox_worker_capabilities
        update_sandbox_worker_capabilities(
            cid, worker_version=key[1], job_types=list(key[0]))
        return True
    except Exception as exc:
        log.warning(f"worker capability persist failed credential={cid}: {exc}")
        return False


def admin_purge_probe_jobs(retention_days: int = 90, dry_run: bool = True) -> dict:
    from src.domains.mgmt.public import purge_terminal_sandbox_worker_jobs
    return purge_terminal_sandbox_worker_jobs(retention_days, dry_run)


def admin_purge_terminal_sandboxes(retention_days: int = 30) -> int:
    from datetime import datetime, timedelta, timezone
    _cut = (datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))).isoformat()
    lost = 0
    with _any_cursor(write=True) as c:
        rows = c.execute(_any_sql("sandbox_expired_terminal_by_provider"), (_cut,)).fetchall() or []
        providers = {str(r[0] or ""): int(r[1] or 0) for r in rows}
        sample_rows = c.execute(_any_sql("sandbox_expired_terminal_samples"), (_cut,)).fetchall() or []
        samples = [{"id": str(r[0]), "provider": str(r[1] or "")} for r in sample_rows]
        cur = c.execute(_any_sql("sandbox_mark_expired_kill_failed_lost"), (_cut,))
        lost = int(getattr(cur, "rowcount", 0) or 0)
        cur = c.execute(_any_sql("sandbox_purge_terminal"), (_cut,))
        deleted = int(getattr(cur, "rowcount", 0) or 0)
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("sandbox_ledger_purged", user_id="system", operator_id="0",
                  detail={"source": "admin_purge_terminal_sandboxes",
                          "retention_days": int(retention_days),
                          "marked_lost": lost, "deleted": deleted,
                          "providers": providers, "samples": samples})
    except Exception as exc:
        log.warning(f"admin_purge_terminal_sandboxes audit failed: {exc}")
    return deleted


def admin_offline_provider_runtimes(provider_id: str, template_id: str, now_iso: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE agent_runtimes SET status='offline', updated_at=? "
                  "WHERE runtime_type='cloud' AND provider_id=? AND template_id=?",
                  (now_iso, str(provider_id), str(template_id)))
        return int(c.rowcount or 0)


def admin_runtime_credential_row(cid: int) -> dict | None:
    with _any_cursor() as c:
        try:
            c.execute("SELECT id, name, scope, status, device_name, cred_type, platform "
                      "FROM runtime_credentials WHERE id=?", (int(cid),))
            row = c.fetchone()
        except Exception:
            c.execute("SELECT id, name, scope, status, device_name "
                      "FROM runtime_credentials WHERE id=?", (int(cid),))
            row = c.fetchone()
            if row:
                row = tuple(row) + ("", "")
    if not row:
        return None
    return {"id": int(row[0]), "name": row[1] or "", "scope": row[2] or "",
            "status": row[3] or "", "device_name": row[4] or "",
            "cred_type": (row[5] if len(row) > 5 else "") or "",
            "platform": (row[6] if len(row) > 6 else "") or ""}


def admin_reissue_runtime_credential(cid: int, token_hash: str, reset_device: bool = False) -> int:
    with _any_cursor(write=True) as c:
        if reset_device:
            c.execute("UPDATE runtime_credentials SET token_hash=?, device_name='' WHERE id=?",
                      (token_hash, int(cid)))
        else:
            c.execute("UPDATE runtime_credentials SET token_hash=? WHERE id=?",
                      (token_hash, int(cid)))
        return int(c.rowcount or 0)


def admin_update_runtime_credential_name(cid: int, name: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET name=? WHERE id=?", (name, int(cid)))
        return int(c.rowcount or 0)


def admin_set_runtime_credential_status(cid: int, status: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET status=? WHERE id=?", (status, int(cid)))
        return int(c.rowcount or 0)


def admin_reset_runtime_credential_device(cid: int) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET device_name='' WHERE id=?", (int(cid),))
        return int(c.rowcount or 0)


def log_task_llm_blocked_audit(task_id: str = "", user_id: str = "",
                               runtime_id: int = 0, engine_type: str = "",
                               mode: str = "", reason: str = "", source: str = "",
                               required_config: str = "") -> bool:
    from src.domains.mgmt.public import log_audit

    try:
        log_audit(
            "task_llm_blocked", user_id=str(user_id or ""), operator_id="0",
            detail={"task_id": str(task_id or ""),
                    "runtime_id": int(runtime_id or 0),
                    "engine_type": str(engine_type or ""),
                    "mode": str(mode or ""),
                    "reason": str(reason or ""),
                    "source": str(source or ""),
                    "required_config": str(required_config or ""),
                    "action": "queue_wait"})
        return True
    except Exception as exc:
        log.warning(f"llm gate audit write failed task={task_id}: {exc}")
        return False


def validate_sandbox_provider_extra_config(platform: str, extra) -> dict:
    adapter = get_adapter(platform)
    if adapter is None:
        return dict(extra or {})
    return adapter.validate_extra_config(extra or {})


def normalize_sandbox_provider_config(platform: str, row: dict):
    adapter = get_adapter(platform)
    if not adapter:
        return None
    return adapter.normalize_db_config(dict(row or {}))


def sandbox_platform_supports(platform: str, capability: str) -> bool:
    adapter = get_adapter(platform)
    return bool(adapter is not None and getattr(adapter, capability, None) is not None)


def mirror_grape_accounts(source_columns, source_rows, target_db, *,
                          dry_run: bool = False) -> dict:
    from src.domains.runtime.account_mirror_store import mirror_from_source
    return mirror_from_source(source_columns, source_rows, target_db, dry_run=dry_run)


def apply_mirrored_grape_accounts(prepared_rows, target_db, *,
                                  dry_run: bool = False, read_count=None,
                                  pre_skipped: int = 0, pre_errors=None,
                                  emit_observability: bool = True) -> dict:
    from src.domains.runtime.account_mirror_store import apply_account_rows
    return apply_account_rows(
        prepared_rows, target_db, dry_run=dry_run, read_count=read_count,
        pre_skipped=pre_skipped, pre_errors=pre_errors,
        emit_observability=emit_observability,
    )


def revert_grape_accounts_mirror(target_db, *, dry_run: bool = False,
                                 emit_observability: bool = True) -> dict:
    from src.domains.runtime.account_mirror_store import revert_mirrored_accounts
    return revert_mirrored_accounts(
        target_db, dry_run=dry_run, emit_observability=emit_observability
    )


def grape_accounts_mirror_status(source_ids, target_db, *,
                                 emit_observability: bool = True) -> dict:
    from src.domains.runtime.account_mirror_store import mirror_status
    return mirror_status(
        source_ids, target_db, emit_observability=emit_observability
    )


def read_mirrored_account_email(account_id: str, stored_email):
    from src.domains.runtime.account_mirror_store import read_mirrored_account_email as _impl
    return _impl(account_id, stored_email)


# -- issue backfill public API (Issue #7692) -------------------------------
# Thin delegates so mgmt domain can trigger/query backfill without importing
# the runtime private module (A11 domain-isolation gate).

def issue_backfill_start(repo_key: str, trigger: str = "manual"):
    from src.domains.runtime.issue_backfill import start_backfill as _impl
    return _impl(repo_key, trigger=trigger)


def issue_backfill_get_batch(repo_key: str, batch_id: str = ""):
    from src.domains.runtime.issue_backfill import get_batch as _impl
    return _impl(repo_key, batch_id)


def issue_backfill_list_items(repo_key: str, batch_id: str):
    from src.domains.runtime.issue_backfill import list_batch_items as _impl
    return _impl(repo_key, batch_id)


def issue_backfill_enqueue_hosting(repo_key: str):
    from src.domains.runtime.issue_backfill import enqueue_hosting_backfill as _impl
    return _impl(repo_key)


__all__ += [
    "apply_mirrored_grape_accounts",
    "grape_accounts_mirror_status",
    "mirror_grape_accounts",
    "read_mirrored_account_email",
    "revert_grape_accounts_mirror",
]
