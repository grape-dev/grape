from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.api.deps import require_no_session_token, require_org_api_user
from src.kernel.issue_ident import native_issue_number
from src.domains.mgmt.org_dispatch import (
    cancel_dispatch,
    create_dispatch,
    get_dispatch_detail,
    list_dispatches,
    retry_target,
)
from src.domains.mgmt.routes.org_repos import (
    _error,
    _require_member,
    _require_team_org,
)
from src.domains.mgmt.routes.org_guard import (
    guard_dispatch_cancel,
    guard_dispatch_create,
    guard_dispatch_retry,
)

router = APIRouter(prefix="/api/orgs", tags=["orgs"])


class CreateDispatchBody(BaseModel):
    org_issue_number: str | int = ""
    targets: list[str] = Field(default_factory=list)
    context: dict | str | None = None
    title: str = ""
    description: str = ""
    scene_id: str = ""
    target_scenes: dict[str, str] = Field(default_factory=dict)
    scene_reasons: dict[str, str] = Field(default_factory=dict)
    done_when: str = "issue_done"
    join_policy: str = "qa_all_success"


@router.post("/{org_id}/dispatches", operation_id="org_dispatches_create",
             summary="Create organization cross-repo dispatch")
@audited
async def create(org_id: str, body: CreateDispatchBody,
                 user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    guard_dispatch_create(user, org_id)
    payload, status = await create_dispatch(
        org_id,
        org_issue_number=native_issue_number(body.org_issue_number),
        targets=list(body.targets or []),
        context=body.context or {},
        title=body.title or "",
        description=body.description or "",
        scene_id=body.scene_id or "",
        target_scenes=dict(body.target_scenes or {}),
        scene_reasons=dict(body.scene_reasons or {}),
        user=user,
        done_when=body.done_when or "issue_done",
        join_policy=body.join_policy or "qa_all_success",
    )
    return JSONResponse(status_code=status, content=payload)


@router.get("/{org_id}/dispatch/scene-catalog",
            operation_id="org_dispatches_scene_catalog",
            summary="Read linked repository scene catalog for dispatch")
def scene_catalog(org_id: str, repo_key: str = "", include: str = "",
                  user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_member(user["id"], org_id)
    if include not in ("", "executable"):
        raise _error(400, "INVALID_INCLUDE", "include must be empty or 'executable'")
    from src.domains.mgmt import org_dispatch_scene

    try:
        return org_dispatch_scene.scene_catalog(
            org_id, repo_key=repo_key,
            include_executable=(include == "executable"), user=user)
    except ValueError as exc:
        raise _error(400, "INVALID_TARGET", str(exc))


@router.get("/{org_id}/dispatches", operation_id="org_dispatches_list",
            summary="List organization dispatches")
def list_items(org_id: str, limit: int = 50, offset: int = 0,
               org_issue_number: str = "",
               org_repo_key: str = "",
               user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_member(user["id"], org_id)
    return list_dispatches(org_id, limit=limit, offset=offset,
                           org_issue_number=org_issue_number,
                           org_repo_key=org_repo_key)


@router.get("/{org_id}/dispatches/{dispatch_id}/context",
            operation_id="org_dispatches_context",
            summary="Get dispatch context snapshot",
            responses={
                403: {"description": "Dispatch context is not visible to this organization"},
                404: {"description": "Organization dispatch not found"},
            })
def context(org_id: str, dispatch_id: str,
            user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_member(user["id"], org_id)
    from src.domains.mgmt.org_context_snapshot import (
        DispatchContextStatus,
        dispatch_context_read,
    )

    bundle, status = dispatch_context_read(org_id, dispatch_id)
    if status == DispatchContextStatus.NOT_FOUND:
        raise _error(404, "ORG_DISPATCH_NOT_FOUND", "Organization dispatch not found")
    if status == DispatchContextStatus.FORBIDDEN:
        raise _error(
            403, "ORG_DISPATCH_FORBIDDEN",
            "Dispatch context is not visible to this organization",
        )
    return bundle


@router.get("/{org_id}/dispatches/{dispatch_id}/context/files",
            operation_id="org_dispatches_context_file",
            summary="Get one dispatch context snapshot file",
            responses={
                403: {"description": "Dispatch context is not visible to this organization"},
                404: {"description": "Dispatch context file not found"},
                410: {"description": "Organization context snapshot is unavailable"},
            })
def context_file(org_id: str, dispatch_id: str,
                 path: str = Query(..., min_length=1, description="manifest 相对路径"),
                 user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_member(user["id"], org_id)
    from src.domains.mgmt.org_context_snapshot import (
        DispatchContextStatus,
        dispatch_context_file_read,
    )

    entry, status = dispatch_context_file_read(org_id, dispatch_id, path)
    if status == DispatchContextStatus.NOT_FOUND:
        raise _error(404, "ORG_DISPATCH_CONTEXT_FILE_NOT_FOUND",
                     "Dispatch context file not found")
    if status == DispatchContextStatus.FORBIDDEN:
        raise _error(
            403, "ORG_DISPATCH_FORBIDDEN",
            "Dispatch context is not visible to this organization",
        )
    if status == DispatchContextStatus.SNAPSHOT_MISSING:
        raise _error(
            410, "ORG_CONTEXT_SNAPSHOT_UNAVAILABLE",
            "Organization context snapshot is unavailable",
        )
    return entry


@router.get("/{org_id}/dispatches/{dispatch_id}", operation_id="org_dispatches_detail",
            summary="Get organization dispatch detail")
def detail(org_id: str, dispatch_id: str,
           user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_member(user["id"], org_id)
    return get_dispatch_detail(org_id, dispatch_id)


@router.post("/{org_id}/dispatches/{dispatch_id}/cancel",
             operation_id="org_dispatches_cancel", summary="Cancel organization dispatch")
@audited
def cancel(org_id: str, dispatch_id: str,
           user: dict = Depends(require_no_session_token)):
    _require_team_org(org_id)
    guard_dispatch_cancel(user, org_id, dispatch_id)
    return cancel_dispatch(org_id, dispatch_id, user=user)


@router.post("/{org_id}/dispatches/{dispatch_id}/targets/{repo_key:path}/retry",
             operation_id="org_dispatches_target_retry", summary="Retry failed dispatch target")
@audited
async def retry(org_id: str, dispatch_id: str, repo_key: str,
                user: dict = Depends(require_no_session_token)):
    _require_team_org(org_id)
    guard_dispatch_retry(user, org_id, dispatch_id)
    if not (repo_key or "").strip():
        raise _error(400, "INVALID_TARGET", "repo_key is required")
    return await retry_target(org_id, dispatch_id, repo_key, user=user)
