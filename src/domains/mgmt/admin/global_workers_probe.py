from __future__ import annotations

import inspect
import json
from functools import wraps

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from src.api.deps import require_admin
from src.domains.mgmt.admin import global_workers_support as _support
from src.domains.mgmt.admin.global_workers_support import (
    _probe_executor_fields,
    _probe_executor_mode,
    maintenance_purge_interval_sec,
    probe_event_retention_days,
)
from src.kernel.config import log

router = APIRouter()


def _audit_job_action(action: str):
    def _decorator(fn):
        @wraps(fn)
        def _wrapped(*args, **kwargs):
            bound = inspect.signature(fn).bind_partial(*args, **kwargs)
            admin = bound.arguments.get("admin") or {}
            provider_id = str(bound.arguments.get("provider_id") or "")
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                _write_job_audit(action, admin, provider_id, {}, exc)
                raise
            _write_job_audit(action, admin, provider_id,
                             result if isinstance(result, dict) else {}, None)
            return result
        return _wrapped
    return _decorator


def _write_job_audit(action: str, admin: dict, provider_id: str,
                     result: dict, error: Exception | None) -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit
        detail = {
            "action": action,
            "provider_id": provider_id,
            "template_id": str(result.get("template_id") or ""),
            "job_id": str(result.get("job_id") or ""),
            "admin": str(admin.get("username") or ""),
            "outcome": "failed" if error is not None else "ok",
        }
        if error is not None:
            detail["error"] = str(error)[:300]
        log_audit("admin_config_saved", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""), detail=detail)
    except Exception as _audit_e:
        log.warning(f"{action} audit failed: {_audit_e}")


_PROBE_JOB_COLS = ("id, provider_id, template_db_id, template_ref, status, result_json, "
                    "error, created_by, created_at, started_at, finished_at, updated_at, "
                    "claimed_by, attempt, lease_until, worker_version")


_PROBE_EVENT_PURGE_LAST = 0.0


def _maybe_purge_probe_events() -> None:
    global _PROBE_EVENT_PURGE_LAST
    import time
    now = time.time()
    if now - _PROBE_EVENT_PURGE_LAST < maintenance_purge_interval_sec():
        return
    _PROBE_EVENT_PURGE_LAST = now
    try:
        from src.domains.mgmt.public import purge_sandbox_worker_job_events
        n = purge_sandbox_worker_job_events(probe_event_retention_days())
        if n:
            log.info(f"worker job events purged: {n}")
    except Exception as e:
        log.warning(f"probe job events purge failed: {e}")
    try:
        from src.domains.mgmt.admin.global_workers_templates import (
            _maybe_purge_scan_jobs,
        )
        _maybe_purge_scan_jobs()
    except Exception as e:
        log.warning(f"scan job purge skipped: {e}")


def _probe_job_row(job_id: str, provider_id: str = ""):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        if provider_id:
            c.execute(f"SELECT {_PROBE_JOB_COLS} FROM grape_t_sandbox_worker_jobs "
                      "WHERE id=? AND provider_id=?", (job_id, provider_id))
        else:
            c.execute(f"SELECT {_PROBE_JOB_COLS} FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        return c.fetchone()


def _probe_job_payload(row) -> dict:
    if not row:
        return {}
    result = {}
    try:
        result = json.loads(row[5] or "{}")
    except (ValueError, TypeError):
        result = {}
    return {
        "job_id": row[0], "provider_id": row[1], "template_id": row[2],
        "template_ref": row[3] or "", "status": row[4],
        "engines": result.get("engines") or [],
        "probe_status": result.get("probe_status") or "",
        "error_code": result.get("error_code") or "",
        "worker_version": row[15] or "",
        "error": row[6] or "", "created_by": row[7] or "",
        "created_at": row[8] or "", "started_at": row[9] or "",
        "finished_at": row[10] or "", "updated_at": row[11] or "",
        "claimed_by": row[12] or "", "attempt": int(row[13] or 0),
        "lease_until": row[14] or "",
    }


def _evict_probe_contexts(job_ids) -> None:
    ids = [str(x) for x in (job_ids or []) if x]
    if not ids:
        return
    try:
        from src.domains.contracts.sandbox_jobs_contract import evict_probe_job_context
        for _jid in ids:
            evict_probe_job_context(_jid)
    except Exception as _e:
        log.warning(f"probe context eviction skipped: {_e}")


def _expire_stale_probe_jobs(provider_id: str = "") -> int:
    import os
    from datetime import datetime, timedelta, timezone

    from src.kernel.session_manager import db, db_lock
    _q = max(30, int(os.environ.get("PROBE_QUEUE_TIMEOUT_SEC", "600") or "600"))
    _r = max(60, int(os.environ.get("PROBE_RUNNING_TIMEOUT_SEC", "1800") or "1800"))
    now = datetime.now(timezone.utc)
    q_cut = (now - timedelta(seconds=_q)).isoformat()
    r_cut = (now - timedelta(seconds=_r)).isoformat()
    from src.kernel.worker_job_contract import ALL_JOB_TYPES as _AJT
    _types = tuple(sorted(set(_AJT) | {"probe"}))
    _ph = ",".join("?" for _ in _types)
    where = f" WHERE job_type IN ({_ph})"
    _type_args = list(_types)
    args = list(_type_args)
    if provider_id:
        where += " AND provider_id=?"
        args.append(provider_id)
    total = 0
    _expired_ids = []
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_worker_jobs " + where +
                  " AND status='queued' AND created_at < ?", (*args, q_cut))
        _expired_ids.extend([str(r[0]) for r in (c.fetchall() or [])])
        c.execute("SELECT id FROM grape_t_sandbox_worker_jobs " + where +
                  " AND status='running' AND started_at < ?", (*args, r_cut))
        _expired_ids.extend([str(r[0]) for r in (c.fetchall() or [])])
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='failed', error=?, "
            "finished_at=?, updated_at=? " + where +
            " AND status='queued' AND created_at < ?",
            ("no Worker claimed before timeout", now.isoformat(), now.isoformat(),
             *args, q_cut))
        total += int(c.rowcount or 0)
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='failed', error=?, "
            "finished_at=?, updated_at=? " + where +
            " AND status='running' AND started_at < ?",
            ("Worker lease/runtime timeout", now.isoformat(), now.isoformat(),
             *args, r_cut))
        total += int(c.rowcount or 0)
        db.commit()
    _evict_probe_contexts(_expired_ids)
    if total:
        log.warning(f"probe jobs expired: {total} (provider={provider_id or '-'})")
    return total


def _recover_stale_probe_jobs(provider_id: str) -> None:
    from datetime import datetime, timedelta, timezone

    from src.kernel.session_manager import db, db_lock
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    _recovered = []
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_worker_jobs WHERE provider_id=? "
                  "AND job_type='probe' AND status='running' AND started_at < ?",
                  (provider_id, cutoff))
        _recovered = [str(r[0]) for r in (c.fetchall() or [])]
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='failed', "
                  "error=CASE WHEN error='' THEN 'probe runner interrupted' ELSE error END, "
                  "finished_at=?, updated_at=? "
                  "WHERE provider_id=? AND job_type='probe' AND status='running' AND started_at < ?",
                  (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat(),
                   provider_id, cutoff))
        db.commit()
    _evict_probe_contexts(_recovered)


def _audit_provider_bound_worker_read_failed(provider_id: str, error: BaseException) -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_provider_bound_worker_read_failed",
                  detail={"action": "admin_provider_bound_worker_read_failed",
                          "provider_id": str(provider_id),
                          "error_type": type(error).__name__,
                          "error": str(error)[:300]})
    except Exception as _audit_e:
        log.warning(f"admin provider bound worker audit failed provider={provider_id}: {_audit_e}")


def _provider_has_bound_worker(provider_id: str) -> bool:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers "
                      "WHERE provider_id=?", (provider_id,))
            row = c.fetchone()
        return bool(row and int(row[0] or 0) > 0)
    except Exception as _e:
        log.warning(f"provider worker binding check failed provider={provider_id}: {_e}")
        _audit_provider_bound_worker_read_failed(provider_id, _e)
        return True


def _cleanup_stale_probe_sandboxes(provider_id: str) -> int:
    import os as _os
    if str(_os.environ.get("WORKER_CLEANUP_JOB_ENABLED", "1")).strip().lower() in (
            "0", "false", "no", "off"):
        return 0
    if not _support.facade()._provider_has_bound_worker(provider_id):
        log.warning(f"probe cleanup skipped provider={provider_id}: no bound worker "
                    f"(enqueue would never be claimed)")
        return 0
    from src.domains.mgmt.public import (
        enqueue_sandbox_worker_job,
        list_active_sandbox_worker_jobs,
    )
    try:
        if list_active_sandbox_worker_jobs(provider_id, "cleanup"):
            return 0
        enqueue_sandbox_worker_job(provider_id, "cleanup", "system-probe-cleanup")
        return 0
    except Exception as _e:
        log.warning(f"probe cleanup enqueue failed provider={provider_id}: {_e}")
        return 0


def _insert_probe_job_if_absent(c, job_id: str, provider_id: str, template_db_id: str,
                                 template_ref: str, created_by: str, now: str,
                                 executor: str) -> int:
    from src.domains.mgmt.public import new_worker_job_trace_id
    from src.kernel.otel import current_trace_id, feature_span, traceparent_header
    _trace_id = new_worker_job_trace_id()
    with feature_span("worker_job.enqueue", {
            "feature": "worker_job", "operation": "enqueue",
            "provider_id": str(provider_id or ""), "job_type": "probe",
            "job_id": str(job_id or "")}) as _span:
        _span_trace_id = current_trace_id(_span)
        if _span_trace_id:
            _trace_id = _span_trace_id
        _trace_payload = {"_trace_id": _trace_id}
        _traceparent = traceparent_header(_span)
        if _traceparent:
            _trace_payload["_traceparent"] = _traceparent
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, template_db_id, template_ref, status, created_by, "
            "created_at, updated_at, payload_json, executor) "
            "SELECT ?,?,?,?,?,?,?,?,?,? FROM (SELECT 1) AS _one "
            "WHERE NOT EXISTS (SELECT 1 FROM grape_t_sandbox_worker_jobs "
            "  WHERE provider_id=? AND template_db_id=? AND job_type='probe' "
            "  AND status IN ('queued','running'))",
            (job_id, provider_id, template_db_id, template_ref, "queued", created_by,
             now, now, json.dumps(_trace_payload, ensure_ascii=False),
             executor, provider_id, template_db_id))
    _n = int(c.rowcount or 0)
    if _n:
        from src.domains.mgmt.public import _bump_worker_job_metric
        _bump_worker_job_metric("probe", "enqueued")
        log.info(f"[worker-job] enqueued job={job_id} type=probe "
                 f"provider={provider_id} trace_id={_trace_id}")
    return _n


class ProbeJobBody(BaseModel):
    force: bool = False


def _probe_parse_engine_names(raw_engines) -> list[str]:
    names: list[str] = []
    try:
        for _e in (json.loads(raw_engines) if raw_engines else []):
            _n = _e.get("engine") if isinstance(_e, dict) else _e
            _n = (_n or "").strip()
            if _n and _n not in names:
                names.append(_n)
    except (ValueError, TypeError, AttributeError):
        return []
    return names


def _probe_cache_hit_response(provider_id: str, tpl_id: str, template_ref: str,
                              engines: list, admin: dict, exec_fields: dict,
                              response: Response = None) -> dict:
    from datetime import datetime as _dt
    from datetime import timezone as _tz
    _now = _dt.now(_tz.utc).isoformat()
    if response is not None:
        response.status_code = 200
    return {
        "job_id": "", "provider_id": provider_id, "template_id": tpl_id,
        "template_ref": template_ref, "status": "succeeded", "engines": engines,
        "probe_status": "ok", "error": "",
        "created_by": admin.get("username") or "admin",
        "created_at": _now, "started_at": "", "finished_at": "",
        "updated_at": _now, "claimed_by": "", "attempt": 0,
        "lease_until": "", "worker_version": "",
        **exec_fields, "reused": True, "cached": True,
    }


def _probe_executor_context(provider_id: str) -> tuple[str, dict]:
    _exec_mode = _probe_executor_mode(provider_id)
    _exec_fields = _probe_executor_fields(provider_id, _exec_mode)
    return _exec_mode, {**_exec_fields,
                        "last_seen": _exec_fields.get("executor_last_seen") or "",
                        "worker_name": _exec_fields.get("executor_worker_name") or ""}


def _probe_template_ref_guard(provider_id: str, tpl_id: str) -> str:
    from src.kernel.session_manager import db as _db_tpl
    from src.kernel.session_manager import db_lock as _lock_tpl
    with _lock_tpl:
        _tc = _db_tpl.cursor()
        _tc.execute("SELECT template_id FROM grape_t_sandbox_templates "
                    "WHERE id=? AND provider_id=?", (tpl_id, provider_id))
        _tr = _tc.fetchone()
    if not _tr:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "TEMPLATE_NOT_FOUND",
                          "message": "template not found"})
    _tpl_ref = str(_tr[0] or "").strip()
    if not _tpl_ref:
        raise HTTPException(status_code=400, detail={"code": 400,
            "error_code": "TEMPLATE_REQUIRED",
            "message": f"template {tpl_id} has no platform template_id; probe job not created"})
    return _tpl_ref


def _probe_cache_first_hit(provider_id: str, tpl_id: str, admin: dict,
                           exec_fields: dict, response: Response = None) -> "dict | None":
    from src.kernel.session_manager import db as _db_cache
    from src.kernel.session_manager import db_lock as _lock_cache
    with _lock_cache:
        _c = _db_cache.cursor()
        _c.execute("SELECT probe_status, source_status, engines FROM grape_t_sandbox_templates "
                   "WHERE id=? AND provider_id=?", (tpl_id, provider_id))
        _crow = _c.fetchone()
        if not (_crow and str(_crow[0] or "") == "ok" and str(_crow[1] or "") == "ready"):
            return None
        _eng = _probe_parse_engine_names(_crow[2])
    if not _eng:
        return None
    return _probe_cache_hit_response(provider_id, tpl_id, "", _eng, admin, exec_fields,
                                     response)


def _probe_capacity_admission(provider_id: str) -> None:
    try:
        import os as _os

        from src.domains.contracts.sandbox_provider_contract import (
            sandbox_provider_capacity_snapshot as _cap,
        )
        _snap = (_cap([provider_id]) or [{}])[0]
        _max = int(_snap.get("max") or 0)
        _active = int(_snap.get("active") or 0)
        _reserve = max(0, int(_os.environ.get("PROBE_CAPACITY_RESERVE", "1") or "1"))
        if _max > 0 and _active >= max(1, _max - _reserve):
            raise HTTPException(status_code=429, detail={"code": 429,
                "error_code": "PROBE_NO_CAPACITY",
                "message": f"provider capacity {_active}/{_max}; probe needs reserve "
                           f"{_reserve} slot(s), retry later"})
    except HTTPException:
        raise
    except Exception as _ce:
        log.warning(f"probe capacity check skipped: {_ce}")


def _probe_locked_template_row(c, tpl_id: str, provider_id: str):
    c.execute("SELECT t.template_id, p.platform, t.probe_status, t.source_status, "
              "t.description, t.engines FROM grape_t_sandbox_templates t "
              "JOIN grape_t_sandbox_provider_config p ON p.id=t.provider_id "
              "WHERE t.id=? AND t.provider_id=?", (tpl_id, provider_id))
    row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "TEMPLATE_NOT_FOUND",
                          "message": "template not found"})
    return row


def _probe_active_job_id(c, provider_id: str, tpl_id: str) -> str:
    c.execute("SELECT id, status FROM grape_t_sandbox_worker_jobs "
              "WHERE provider_id=? AND template_db_id=? AND job_type='probe' "
              "AND status IN ('queued','running') "
              "ORDER BY created_at DESC LIMIT 1", (provider_id, tpl_id))
    _active = c.fetchone()
    return str(_active[0]) if _active else ""


def _probe_reuse_response(job_id: str, provider_id: str, exec_fields: dict,
                          *, deduped: bool = False) -> dict:
    payload = {**_probe_job_payload(_probe_job_row(job_id, provider_id)),
               **exec_fields, "reused": True}
    if deduped:
        payload["deduped"] = True
    return payload


_PROBE_PROVIDER_MAX_CONCURRENCY_DEFAULT = 2


def probe_provider_max_concurrency() -> int:
    from src.kernel.env_values import env_int

    return env_int("PROBE_PROVIDER_MAX_CONCURRENCY",
                   _PROBE_PROVIDER_MAX_CONCURRENCY_DEFAULT, minimum=1)


def _probe_concurrency_guard(c, provider_id: str) -> None:
    _max_conc = probe_provider_max_concurrency()
    c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
              "WHERE provider_id=? AND job_type='probe' "
              "AND status IN ('queued','running')", (provider_id,))
    if int((c.fetchone() or [0])[0] or 0) >= _max_conc:
        raise HTTPException(status_code=429, detail={
            "code": 429, "error_code": "PROBE_CONCURRENCY_FULL",
            "message": f"provider probe concurrency limit reached ({_max_conc})"})


@router.post("/global-workers/{provider_id}/templates/{tpl_id}/probe-jobs",
             operation_id="admin_global_template_probe_job",
             summary="Enqueue an async template probe job", status_code=202)
@_audit_job_action("admin_probe_job_enqueued")
def admin_create_probe_job(provider_id: str, tpl_id: str, body: ProbeJobBody = None,
                           admin: dict = Depends(require_admin),
                           response: Response = None):
    _support.facade()._require_global_provider(provider_id)
    from datetime import datetime, timezone

    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    _support.facade()._recover_stale_probe_jobs(provider_id)
    _exec_mode, _exec_fields = _probe_executor_context(provider_id)
    _tpl_ref_guard = _probe_template_ref_guard(provider_id, tpl_id)
    if not (body and body.force):
        _hit = _probe_cache_first_hit(provider_id, tpl_id, admin, _exec_fields, response)
        if _hit is not None:
            return _hit
    _probe_capacity_admission(provider_id)
    with db_lock:
        c = db.cursor()
        row = _probe_locked_template_row(c, tpl_id, provider_id)
        if not (body and body.force) and str(row[2] or "") == "ok" and str(row[3] or "") == "ready":
            _cached = _probe_parse_engine_names(row[5])
            if _cached:
                return _probe_cache_hit_response(provider_id, tpl_id, _tpl_ref_guard,
                                                 _cached, admin, _exec_fields, response)
        _active = _probe_active_job_id(c, provider_id, tpl_id)
        if _active:
            return _probe_reuse_response(_active, provider_id, _exec_fields)
        _probe_concurrency_guard(c, provider_id)
        job_id = new_row_uid()
        now = datetime.now(timezone.utc).isoformat()
        _inserted = _insert_probe_job_if_absent(
            c, job_id, provider_id, tpl_id, _tpl_ref_guard,
            admin.get("username") or "admin", now, _exec_mode)
        if not _inserted:
            _act = _probe_active_job_id(c, provider_id, tpl_id)
            if _act:
                db.commit()
                return _probe_reuse_response(_act, provider_id, _exec_fields, deduped=True)
        db.commit()
    return {**_probe_job_payload(_probe_job_row(job_id, provider_id)),
            **_exec_fields, "reused": False}


@router.get("/global-workers/{provider_id}/probe-jobs",
            operation_id="admin_global_probe_job_list",
            summary="List async probe jobs for a provider")
def admin_list_probe_jobs(provider_id: str, active: int = 1,
                          admin: dict = Depends(require_admin)):
    from src.kernel.db_registry import cursor_for
    _support.facade()._expire_stale_probe_jobs(provider_id)
    _support.facade()._recover_stale_probe_jobs(provider_id)
    _maybe_purge_probe_events()
    with cursor_for("mgmt") as c:
        if active:
            c.execute(f"SELECT {_PROBE_JOB_COLS} FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id=? AND job_type='probe' AND status IN ('queued','running') "
                      "ORDER BY created_at", (provider_id,))
        else:
            c.execute(f"SELECT {_PROBE_JOB_COLS} FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id=? ORDER BY created_at DESC LIMIT 100", (provider_id,))
        rows = c.fetchall()
    return {"jobs": [_probe_job_payload(r) for r in rows]}


@router.get("/global-workers/{provider_id}/probe-jobs/{job_id}",
            operation_id="admin_global_probe_job_get",
            summary="Get async template probe job status")
def admin_get_probe_job(provider_id: str, job_id: str, admin: dict = Depends(require_admin)):
    _support.facade()._expire_stale_probe_jobs(provider_id)
    row = _probe_job_row(job_id, provider_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROBE_JOB_NOT_FOUND",
                          "message": "probe job not found"})
    return _probe_job_payload(row)


class ProbeResponse(BaseModel):
    template_id: str
    probe_status: str
    engines: list
