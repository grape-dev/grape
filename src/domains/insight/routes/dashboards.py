"""用户自定义看板 API。

挂在 insight observability router 下（同前缀 /api/obs）：
- GET  /api/obs/q/metrics/catalog     指标目录（含 visibility 裁剪）
- GET  /api/obs/dashboards            列出可见看板
- POST /api/obs/dashboards            新建（保存校验 422 带原因）
- GET  /api/obs/dashboards/{id}       读取（含 can_edit；越权 404）
- PUT  /api/obs/dashboards/{id}       修改（owner / repo admin；越权 404）
- DELETE /api/obs/dashboards/{id}     软删（owner / repo admin；越权 404）

边界铁律：同 observability.py 头部声明（越权 404；不给平台基础设施）。
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.api.deps import require_org_member
from src.kernel.config import log

router = APIRouter(prefix="/api/obs", tags=["observability"])


@router.get(
    "/q/metrics/catalog",
    operation_id="obs_metrics_catalog",
    summary="Metric catalog for user-defined dashboards (visibility-filtered)",
    description=(
        "Enumerates the metrics a caller may bind to dashboard components: supported"
        " dims, unit, aggregation, viz suggestions and visibility. Admin-level"
        " metrics (platform ops) are only visible to org owner/admin. The catalog"
        " contains no data; row-level authorization happens at query time."
    ),
)
def obs_metrics_catalog(user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import dashboard_catalog
    try:
        return dashboard_catalog.catalog_payload(user)
    except Exception as e:
        log.warning(f"obs/q/metrics/catalog failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "catalog failed"})


class DashboardBody(BaseModel):
    name: str
    repo_key: str = ""
    layout: Dict[str, Any]


def _store():
    from src.domains.insight.observability import dashboard_store
    return dashboard_store


def _bad(reason: str) -> HTTPException:
    # A1: layout validation failure returns 422 per published contract
    # (help/api/16-auth-and-misc.md), not 400.
    return HTTPException(status_code=422, detail={"code": 422, "message": reason})


def _not_found() -> HTTPException:
    # 404：不暴露存在性（同 RepoNotVisible 语义）
    return HTTPException(status_code=404, detail={"code": 404, "message": "dashboard not found"})


@router.get(
    "/dashboards",
    operation_id="obs_dashboards_list",
    summary="List visible dashboards (own + platform default + visible repo-level)",
)
def obs_dashboards_list(repo: str = "", user: dict = Depends(require_org_member)):
    try:
        rows = _store().list_dashboards(user, repo_key=repo)
    except Exception as e:
        log.warning(f"obs/dashboards list failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "list failed"})
    return {"dashboards": [
        {"id": d["id"], "name": d["name"], "repo_key": d["repo_key"],
         "is_default": d["is_default"], "owner_user_id": d["owner_user_id"],
         "schema_version": d["schema_version"], "updated_at": d["updated_at"],
         "layout": d["layout"]}
        for d in rows
    ]}


@router.post(
    "/dashboards",
    operation_id="obs_dashboards_create",
    summary="Create a dashboard (server-side layout validation)",
)
def obs_dashboards_create(body: DashboardBody, user: dict = Depends(require_org_member)):
    st = _store()
    try:
        out = st.create_dashboard(user, body.name, body.repo_key, body.layout)
    except st.LayoutValidationError as e:
        raise _bad(e.reason)
    except Exception as e:
        log.warning(f"obs/dashboards create failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "create failed"})
    return out


@router.get(
    "/dashboards/{dashboard_id}",
    operation_id="obs_dashboards_get",
    summary="Get one dashboard (404 when not visible)",
)
def obs_dashboards_get(dashboard_id: str, user: dict = Depends(require_org_member)):
    st = _store()
    try:
        d = st.get_dashboard(user, dashboard_id)
    except st.LayoutNotVisible:
        raise _not_found()
    except Exception as e:
        log.warning(f"obs/dashboards get failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "get failed"})
    return d


@router.put(
    "/dashboards/{dashboard_id}",
    operation_id="obs_dashboards_update",
    summary="Update dashboard name/layout (owner or repo admin; platform default is immutable)",
)
def obs_dashboards_update(dashboard_id: str, body: DashboardBody,
                          user: dict = Depends(require_org_member)):
    st = _store()
    try:
        out = st.update_dashboard(user, dashboard_id, body.name, body.layout)
    except st.LayoutNotVisible:
        raise _not_found()
    except st.LayoutForbidden:
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "not creator nor repo admin"})
    except st.LayoutValidationError as e:
        raise _bad(e.reason)
    except Exception as e:
        log.warning(f"obs/dashboards update failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "update failed"})
    return out


@router.delete(
    "/dashboards/{dashboard_id}",
    operation_id="obs_dashboards_delete",
    summary="Soft-delete a dashboard (owner or repo admin)",
)
def obs_dashboards_delete(dashboard_id: str, user: dict = Depends(require_org_member)):
    st = _store()
    try:
        st.delete_dashboard(user, dashboard_id)
    except st.LayoutNotVisible:
        raise _not_found()
    except st.LayoutForbidden:
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "not creator nor repo admin"})
    except Exception as e:
        log.warning(f"obs/dashboards delete failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "delete failed"})
    return {"deleted": dashboard_id}


@router.get(
    "/tasks/{task_id}/events",
    operation_id="obs_task_events_sse",
    summary="AG-UI event stream for one task (SSE; task-detail visibility applies)",
    description=(
        "Streams a task's task_messages rows as AG-UI 1.0 events over SSE."
        " Authorization follows the task-detail page (task not visible -> 404)."
        " Reconnect with Last-Event-ID = last received seq to resume incrementally."
        " Stream ends with RUN_FINISHED once the task reaches a terminal status."
        " Disabled with 503 when the required stream configuration environment"
        " variables are missing or invalid."
    ),
)
async def obs_task_events_sse(task_id: str, request: Request,
                              last_event_id: str = "",
                              user: dict = Depends(require_org_member)):
    """AG-UI 实时流（设计文档 §5）：授权 = 任务详情同权，越权 404。"""
    from fastapi.responses import StreamingResponse
    from src.domains.insight.observability import task_events as te
    try:
        # 授权在流建立前（assert_task_visible），不在生成器里（避免流中途 403 帧歧义）
        te.assert_task_visible(user, task_id)
    except te.TaskNotVisible:
        raise _not_found()
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"obs/tasks/{task_id}/events authz failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "events failed"})
    if not te.ag_ui_available():
        # ag-ui-protocol 未安装（requirements 已声明；个别精简环境缺装时端点
        # 结构化降级 501，不炸进程。
        raise HTTPException(
            status_code=501, detail={
                "code": 501,
                "message": "ag-ui-protocol is not installed; task event "
                           "stream unavailable on this deployment",
            })
    try:
        te.load_stream_config()
    except te.TaskEventsConfigError as e:
        raise HTTPException(status_code=503, detail={"code": 503, "message": str(e)})
    resume_id = (request.headers.get("last-event-id") or "").strip() or last_event_id
    return StreamingResponse(
        te.stream_task_events(user, task_id, last_event_id=resume_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class GenerateBody(BaseModel):
    request: str
    repo_key: str = ""


@router.post(
    "/dashboards/generate",
    operation_id="obs_dashboards_generate",
    summary="Submit an async dashboard layout generation job (tier 2)",
    description=(
        "Accepts a natural-language request after synchronous request validation and"
        " enqueues an asynchronous generation job, returning 202 {job_id, status, route}"
        " immediately. Poll GET /api/obs/dashboards/generate/jobs/{job_id} for the result."
        " The generated layout must pass the exact same server-side validation as manual"
        " saves; validation failures return 422 with the reason on both request acceptance"
        " and the poll endpoint. Does NOT persist the dashboard - the client previews it"
        " and saves via POST /obs/dashboards."
    ),
)
def obs_dashboards_generate(body: GenerateBody, user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import dashboard_generate as gen
    try:
        job_id = gen.start_generate_job(user, body.request, repo_key=body.repo_key)
    except gen.GenerateError as e:
        raise HTTPException(status_code=422, detail={"code": 422, "message": e.reason})
    except gen.GenerateBusy as e:
        raise HTTPException(status_code=429, detail={"code": 429, "message": str(e)})
    except Exception as e:
        log.warning(f"obs/dashboards/generate failed user={user.get('id')}: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "generate failed"})
    return JSONResponse(status_code=202, content={
        "job_id": job_id,
        "status": "running",
        "route": {
            "method": "GET",
            "path": f"/api/obs/dashboards/generate/jobs/{job_id}",
        },
    })


@router.get(
    "/dashboards/generate/jobs/{job_id}",
    operation_id="obs_dashboards_generate_job",
    summary="Poll a dashboard layout generation job",
    description=(
        "Returns {job_id, status: running} while the job runs,"
        " {job_id, status: done, result: {name, repo_key, layout}} on success,"
        " and the generation reason with HTTP 422 (or 500 for engine/runtime failure)"
        " when the job failed validation or execution. Unknown jobs return 404;"
        " another user's job returns 403."
    ),
)
def obs_dashboards_generate_job(job_id: str, user: dict = Depends(require_org_member)):
    from src.domains.insight.observability import dashboard_generate as gen
    state, job = gen.lookup_generate_job(job_id, user)
    if state == gen.JOB_STATE_FORBIDDEN:
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "not creator of generate job"})
    if state == gen.JOB_STATE_NOT_FOUND or job is None:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "generate job not found"})
    status = str(job.get("status") or "")
    if status == "running":
        return {"job_id": job_id, "status": "running"}
    if status == "done":
        return {"job_id": job_id, "status": "done", "result": job.get("result")}
    code = int(job.get("error_status") or 422)
    raise HTTPException(status_code=code, detail={
        "code": code,
        "message": job.get("error") or "generate failed",
        "job_id": job_id,
        "status": "error",
    })
