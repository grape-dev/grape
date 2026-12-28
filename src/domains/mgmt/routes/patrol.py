from __future__ import annotations
from src.kernel.audit.decorators import audited

import asyncio

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from src.api.exception_handlers import INTERNAL_ERROR_MESSAGE
from pydantic import BaseModel

from src.api.deps import (get_user_or_none, require_admin as _require_admin,
                          require_no_session_token)
from src.api.patrol import PatrolScanInProgress, run_patrol_once
from src.kernel.session_manager import db, db_lock

router = APIRouter(prefix="/api/patrol", tags=["patrol"])

def require_admin(
    request: Request = None,
    authorization: str = Header(None),
    _contract_visibility: dict | None = Depends(get_user_or_none),
) -> dict:
    return _require_admin(request=request, authorization=authorization)



@router.get("/findings", operation_id="grape_t_patrol_findings_list",
            summary="Patrol findings list",
            description="Read-only anomaly list from the chain patrol scanner (broken handoff chains, zombie tasks, stalled issues). Unowned findings are pinned to the top.")
def list_findings(status: str = Query("", description="filter by status (open/claiming/compensated/dismissed/false_positive/permanent_failure/needs_human)"),
                  kind: str = Query("", description="filter by kind (broken_chain/zombie_running_signal/...)"),
                  limit: int = Query(100, ge=1, le=500),
                  user: dict = Depends(require_no_session_token)):
    _norm = (lambda v: v if isinstance(v, int) else 0)
    if not isinstance(limit, int) or limit < 1:
        limit = 100
    uid = str(user.get("id") or "")
    where, params = [], []
    if status:
        where.append("status=?")
        params.append(status)
    if kind:
        where.append("kind=?")
        params.append(kind)
    is_admin = False
    with db_lock:
        try:
            c = db.cursor()
            c.execute("SELECT id FROM admin_accounts WHERE id=?", (uid,))
            is_admin = bool(c.fetchone())
        except Exception:
            is_admin = False
    if not is_admin:
        where.append("owner=?")
        params.append(uid)
    sql = ("SELECT id, kind, task_id, event_seq, repo_key, issue_id, owner, detail, "
           "suggestion, status, action_meta, created_at, updated_at FROM grape_t_patrol_findings")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY (owner=0) DESC, created_at DESC, id DESC LIMIT ?"
    params.append(limit)
    with db_lock:
        c = db.cursor()
        try:
            c.execute(sql, tuple(params))
            rows = c.fetchall()
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e
    return {
        "status": "ok",
        "total": len(rows),
        "findings": [
            {"id": r[0], "kind": r[1], "task_id": r[2] or "", "event_seq": r[3] or 0,
             "repo_key": r[4] or "", "issue_id": r[5] or "", "owner": _norm(r[6]),
             "detail": r[7] or "", "suggestion": r[8] or "", "status": r[9] or "open",
             "action_meta": r[10] or "", "created_at": r[11] or "", "updated_at": r[12] or ""}
            for r in rows
        ],
    }


class DismissBody(BaseModel):
    reason: str = ""


@router.post("/findings/{finding_id}/dismiss", operation_id="grape_t_patrol_findings_dismiss",
             summary="Dismiss a patrol finding",
             description="Mark a finding as dismissed (false alarm acknowledged by the repo owner). Ownership enforced: only the finding owner or an admin can dismiss (unowned findings are admin-only). Read-only scan keeps re-detecting, but the unique constraint keeps the dismissed row stable.")
@audited
def dismiss_finding(finding_id: str, body: DismissBody = None, user: dict = Depends(require_no_session_token)):
    body = body or DismissBody()
    from src.api.patrol import _now_iso
    uid = str(user.get("id") or "")
    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT owner FROM grape_t_patrol_findings WHERE id=?", (finding_id,))
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail={"code": 404,
                                                             "message": "finding 不存在"})
            owner = row[0]
            owner = str(row[0] or "").strip()
            if owner != uid or owner in ("", "0"):
                c.execute("SELECT id FROM admin_accounts WHERE id=?", (uid,))
                if not c.fetchone():
                    raise HTTPException(status_code=403, detail={"code": 403,
                                                                 "message": "仅 finding 归属人或管理员可收敛"})
            c.execute(
                "UPDATE grape_t_patrol_findings SET status='dismissed', action_meta=?, updated_at=? "
                "WHERE id=? AND status='open'",
                (body.reason or "dismissed by user", _now_iso(), finding_id))
            db.commit()
            if c.rowcount != 1:
                raise HTTPException(status_code=404, detail={"code": 404,
                                                             "message": "finding 已非 open 状态"})
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e
    return {"status": "ok", "id": finding_id, "finding_status": "dismissed"}


@router.post("/scan", operation_id="patrol_scan_run",
             summary="Trigger one patrol scan round manually",
             description="Manually run one detection round (scan-only: detection + findings insert + terminal-findings retention cleanup; NO compensation and NO leader claim — compensation stays on the automatic leader-gated loop). The synchronous scan runs off the event loop via asyncio.to_thread. Single-flight: a scan already in progress returns 409 (the automatic leader-gated loop is the symmetric gate for automatic rounds).")
@audited
async def scan_run(user: dict = Depends(require_admin)):
    global _scan_in_flight
    if _scan_in_flight:
        raise HTTPException(status_code=409, detail={"code": 409,
                                                     "message": "巡检轮已在执行中，请稍后重试"})
    _scan_in_flight = True
    try:
        stats = await asyncio.to_thread(run_patrol_once, "")
    except Exception as e:
        if isinstance(e, PatrolScanInProgress):
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": "巡检轮已在执行中，请稍后重试"})
        raise HTTPException(status_code=500, detail={"code": 500,
                                                     "message": f"巡检轮执行失败: {e}"})
    finally:
        _scan_in_flight = False
    return {"status": "ok", "scan": stats}


_scan_in_flight = False


class PipelineAdvanceBody(BaseModel):
    limit: int = 200
    lookback_hours: float | None = None


@router.post("/pipeline-advance", operation_id="patrol_pipeline_advance_run",
             summary="Run one deterministic pipeline advance round",
             description="Manually run the DB-driven convergence pass: completed tasks whose Issue stage is still the completed agent are advanced by scene next/handoff (idempotent, independent of skills or in-process completion hooks). Does not require an explicit agent handoff; safe to call repeatedly.")
@audited
async def pipeline_advance_run(body: PipelineAdvanceBody = None,
                               user: dict = Depends(require_admin)):
    from src.domains.mgmt.auth.audit import log_audit
    from src.domains.runtime import public as _rt_public
    from src.domains.insight import public as _insight_public

    b = body or PipelineAdvanceBody()
    limit = max(1, min(int(b.limit or 200), 1000))
    try:
        stats = await asyncio.to_thread(
            _rt_public.reconcile_pipeline_progress, limit, b.lookback_hours)
        _insight_public.obs_loop_beat("pipeline_advance")
    except Exception as e:
        _insight_public.obs_loop_fail("pipeline_advance", e)
        raise
    uid = str(user.get("id") or 0)
    log_audit(
        "issue_pipeline_advanced",
        user_id=uid, operator_id=uid,
        detail={"source": "manual", "limit": limit,
                "advanced": int(stats.get("advanced") or 0),
                "scanned": int(stats.get("scanned") or 0),
                "skipped": int(stats.get("skipped") or 0),
                "actions": (stats.get("actions") or [])[:50]},
    )
    return {"status": "ok", "advance": stats}
