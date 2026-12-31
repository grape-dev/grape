"""Sandbox template probe job enqueue and automatic scheduling."""
from __future__ import annotations

from datetime import datetime, timezone

from src.kernel import db_registry
from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS

from .governance import sandbox_provider_scope


def enqueue_sandbox_template_probe_job(cursor, provider_id: str, template_db_id,
                                       template_ref: str, created_by: str, now: str,
                                       *, skip_terminal_failed: bool = False) -> dict:
    """在既有写事务内入队一条 probe job，统一 active/失败终态/并发门/去重口径。

    返回 ``{"job_id", "inserted", "status"}``；``status`` 为
    queued/reused/skipped_failed/conflict。并发门满时原样抛出 429。
    """
    from src.domains.mgmt.admin import global_workers_probe as _gp
    from src.kernel.sandbox_uid import new_row_uid

    if skip_terminal_failed:
        cursor.execute(
            "SELECT status FROM grape_t_sandbox_worker_jobs "
            "WHERE provider_id=? AND template_db_id=? AND job_type='probe' "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (provider_id, template_db_id))
        _latest = cursor.fetchone()
        if _latest and str(_latest[0] or "").lower() in ("dead_letter", "failed"):
            return {"job_id": "", "inserted": 0, "status": "skipped_failed"}
    active = _gp._probe_active_job_id(cursor, provider_id, template_db_id)
    if active:
        return {"job_id": active, "inserted": 0, "status": "reused"}
    _gp._probe_concurrency_guard(cursor, provider_id)
    job_id = new_row_uid()
    inserted = _gp._insert_probe_job_if_absent(
        cursor, job_id, provider_id, template_db_id, template_ref,
        str(created_by or "")[:64], now, "worker")
    if int(inserted or 0) > 0:
        return {"job_id": job_id, "inserted": 1, "status": "queued"}
    active = _gp._probe_active_job_id(cursor, provider_id, template_db_id)
    if active:
        return {"job_id": active, "inserted": 0, "status": "reused"}
    return {"job_id": "", "inserted": 0, "status": "conflict"}


def schedule_sandbox_template_probe_jobs(provider_id: str, *, scope: str | None = None,
                                         created_by: str = "template-probe-scheduler") -> dict:
    """服务端自动排程 Probe job：pending/stale/failed/partial 的已发布启用模板。

    只对 user/repo scope 生效（global 管理台既有流程不变）。复用 worker job
    体系的容量门、并发门、去重与失败次数上限：最近一次 probe job 已终态失败/
    死信的模板不再自动重排，由用户面 Probe 入口显式触发。
    """
    from fastapi import HTTPException
    from src.domains.mgmt.admin import global_workers_probe as _gp

    pid = str(provider_id or "").strip()
    if not pid:
        return {"scheduled": 0, "job_ids": [], "skipped": "no_provider"}
    _scope = str(scope or sandbox_provider_scope(pid)).strip().lower()
    if _scope not in ("user", "repo"):
        return {"scheduled": 0, "job_ids": [], "skipped": "scope"}
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT enabled FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        prow = c.fetchone()
        if not prow:
            return {"scheduled": 0, "job_ids": [], "skipped": "provider_missing"}
        if not int(prow[0] or 0):
            return {"scheduled": 0, "job_ids": [], "skipped": "provider_disabled"}
        c.execute(
            "SELECT t.id, t.template_id FROM grape_t_sandbox_templates t "
            "WHERE t.provider_id=? AND COALESCE(t.review_status,'')='published' "
            "AND COALESCE(t.enabled,0)=1 AND COALESCE(t.source_status,'')='ready' "
            "AND COALESCE(t.probe_status,'pending') IN ('pending','stale','failed','partial') "
            "AND COALESCE(t.template_id,'')<>'' ORDER BY t.id", (pid,))
        candidates = [(str(r[0] or ""), str(r[1] or "")) for r in (c.fetchall() or [])
                      if str(r[0] or "") and str(r[1] or "")]
    if not candidates:
        return {"scheduled": 0, "job_ids": [], "skipped": "no_candidates"}
    try:
        _gp._probe_capacity_admission(pid)
    except HTTPException as _cap_err:
        log.info(f"template probe auto schedule skipped provider={pid}: {_cap_err}")
        return {"scheduled": 0, "job_ids": [], "skipped": "capacity"}
    except DB_ERRORS as _cap_err:
        log.warning(f"template probe auto schedule capacity read failed provider={pid}: {_cap_err}")
        return {"scheduled": 0, "job_ids": [], "skipped": "capacity"}
    scheduled: list[str] = []
    with db_registry.cursor_for("mgmt", write=True) as c:
        for tpl_db_id, tpl_ref in candidates:
            try:
                res = enqueue_sandbox_template_probe_job(
                    c, pid, tpl_db_id, tpl_ref,
                    str(created_by or "template-probe-scheduler")[:64],
                    datetime.now(timezone.utc).isoformat(), skip_terminal_failed=True)
            except HTTPException as _e:
                log.info(f"template probe auto schedule stopped provider={pid}: {_e}")
                break
            except DB_ERRORS as _e:
                log.warning(f"template probe auto schedule stopped provider={pid}: {_e}")
                break
            if res["status"] == "queued":
                scheduled.append(res["job_id"])
            elif res["status"] in ("reused", "skipped_failed"):
                continue
            else:
                break
    if scheduled:
        log.info(f"template probe auto scheduled provider={pid} jobs={len(scheduled)}")
    return {"scheduled": len(scheduled), "job_ids": scheduled, "skipped": ""}
