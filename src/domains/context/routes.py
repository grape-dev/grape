import base64
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.routing import APIRoute
from fastapi.responses import Response
from pydantic import BaseModel

from src.api.deps import get_current_user_or_api_key
from src.domains.context.aci import (
    ACI_VERSION,
    Artifact,
    ClaimState,
    Envelope,
    Lifecycle,
    Manifest,
    SearchFilter,
    WriteOutcome,
    WriteResult,
    View,
    Visibility,
    WriteOp,
    negotiate_aci_version,
)
from src.domains.context.core.engine import ContextError, Denied, Invalid
from src.domains.context.service import ContextService

def negotiate_version(request: Request):
    requested = (
        request.headers.get("X-ACI-Version")
        or request.headers.get("X-Context-API-Version")
        or request.query_params.get("api_version")
    )
    resolved = negotiate_aci_version(requested)
    if not resolved:
        raise HTTPException(
            400,
            detail={
                "code": 400,
                "error_code": "UNSUPPORTED_ACI_VERSION",
                "message": f"unsupported ACI version; supported={ACI_VERSION}",
                "requested": requested or "",
                "supported_versions": [ACI_VERSION],
            },
        )
    return resolved or ACI_VERSION


class _ACIRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        async def handler(request: Request):
            response = await original(request)
            response.headers["X-ACI-Version"] = ACI_VERSION
            return response
        return handler


router = APIRouter(prefix="/api/context", tags=["context"],
                   dependencies=[Depends(negotiate_version)],
                   route_class=_ACIRoute)


def _principal(user: dict) -> str:
    auth = str(user.get("auth_type") or user.get("token_type") or "")
    uid = str(user.get("id") or "")
    if auth == "session_token":
        return f"agent:{user.get('session_key') or ''}:u:{uid}"
    if auth == "takeover":
        return f"takeover:{user.get('session_key') or ''}:u:{uid}"
    if auth == "internal":
        return f"service:{user.get('username') or 'internal'}"
    return f"u:{uid}"


def _envelope(request: Request, user: dict, scope: str, purpose: str, clearance: str) -> Envelope:
    principal = _principal(user)
    try:
        requested = Visibility(clearance or Visibility.TEAM.value)
    except ValueError as exc:
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_CLEARANCE"}) from exc
    if not scope:
        raise HTTPException(400, detail={"code": 400, "error_code": "SCOPE_REQUIRED"})
    from src.domains.context.domain.scope import is_valid_scope
    if not is_valid_scope(scope):
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_SCOPE",
                                          "message": "scope must be repo:<provider>:<owner>/<repo> or org:<org_id>"})
    scope = _canonical_scope(scope)
    service = _service(request)
    visibility = service.policy.resolve_clearance(user, scope, requested)
    return Envelope(principal=principal, scope=scope, purpose=purpose or "", clearance=visibility)


def _canonical_scope(scope: str) -> str:
    from src.domains.context.domain.scope import org_id_from_scope, repo_key_from_scope, scope_for_org, scope_for_repo
    repo_key = repo_key_from_scope(scope)
    if repo_key:
        return scope_for_repo(repo_key)
    org_id = org_id_from_scope(scope)
    return scope_for_org(org_id) if org_id else scope


def _service(request: Request) -> ContextService:
    service = getattr(request.app.state, "context_service", None)
    if service is None:
        from src.domains.context.wiring import get_service
        service = get_service()
        request.app.state.context_service = service
    return service


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, Denied):
        return HTTPException(403, detail={"code": 403, "error_code": "CONTEXT_DENIED", "message": str(exc)})
    if isinstance(exc, Invalid):
        return HTTPException(400, detail={"code": 400, "error_code": "CONTEXT_INVALID", "message": str(exc)})
    if isinstance(exc, ContextError):
        return HTTPException(409, detail={"code": 409, "error_code": "CONTEXT_CONFLICT", "message": str(exc)})
    raise exc


def _publish_status(result: WriteResult) -> int:
    if result.outcome == WriteOutcome.OK:
        return 200
    if result.outcome == WriteOutcome.DENIED:
        return 403
    if result.outcome == WriteOutcome.INVALID:
        return 400
    return 409


def _publish_body(result: WriteResult) -> dict:
    return {
        "outcome": result.outcome.value,
        "version": result.version,
        "detail": result.detail,
    }


def _artifact_dict(artifact: Artifact) -> dict:
    return {
        "unit_key": artifact.unit_key,
        "view": artifact.view.value,
        "visibility": artifact.visibility.value,
        "status": artifact.status.value,
        "content_hash": artifact.content_hash,
    }


class ResolveBody(BaseModel):
    scope: str
    purpose: str = ""
    clearance: str = "team"


class CeilingBody(BaseModel):
    scope: str
    ceiling: str
    purpose: str = ""
    clearance: str = "team"


class StageBody(BaseModel):
    scope: str
    content: str
    encoding: str = "text"
    purpose: str = ""
    clearance: str = "team"


class UploadBody(BaseModel):
    scope: str
    unit_key: str
    title: str = ""
    content: str
    encoding: str = "text"
    visibility: str = "team"
    purpose: str = ""
    clearance: str = "team"
    idem_key: Optional[str] = None


class PublishBody(BaseModel):
    scope: str
    base: Optional[int] = None
    idem_key: str
    content_hash: str
    manifest: dict
    purpose: str = ""
    clearance: str = "team"


class OperateBody(BaseModel):
    scope: str
    base: Optional[int] = None
    idem_key: str
    purpose: str = ""
    clearance: str = "team"


class RetireBody(OperateBody):
    unit_key: str


class RedactBody(OperateBody):
    content_hash: str
    approval_id: str = ""
    reason: str = ""


class RestoreBody(OperateBody):
    content_hash: str
    approval_id: str = ""
    reason: str = ""


class ClaimStateBody(OperateBody):
    content_hash: str = ""
    target_hash: str = ""
    claim_id: str
    state: str
    approval_id: str = ""
    reason: str = ""


class ApprovalBody(BaseModel):
    scope: str
    approval_id: str = ""
    action: str = ""
    target_hash: str = ""
    purpose: str = ""
    clearance: str = "team"


def _decode_content(content: str, encoding: str) -> bytes:
    if encoding == "base64":
        try:
            return base64.b64decode(content.encode("ascii"))
        except Exception as exc:
            raise Invalid("invalid base64 content") from exc
    return content.encode("utf-8")


def _artifact_from_dict(data: dict) -> Artifact:
    return Artifact(
        unit_key=str(data["unit_key"]),
        view=View(str(data["view"])),
        visibility=Visibility(str(data.get("visibility", "team"))),
        status=Lifecycle(str(data.get("status", "active"))),
        content_hash=str(data["content_hash"]),
    )


def _claim_from_dict(data: dict):
    from src.domains.context.aci import Claim
    return Claim(
        id=str(data["id"]),
        state=ClaimState(str(data.get("state", "active"))),
        evidence=tuple(str(x) for x in (data.get("evidence") or ())),
        unit_key=str(data.get("unit_key") or ""),
    )


def _citation_from_dict(data: dict):
    from src.domains.context.aci import Citation
    return Citation(
        id=str(data["id"]),
        source_ref=str(data.get("source_ref", "")),
        source_hash=str(data.get("source_hash", "")),
        verified=bool(data.get("verified", False)),
    )


def _edge_from_dict(data: dict):
    from src.domains.context.aci import Edge
    return Edge(src=str(data["src"]), rel=str(data["rel"]), dst=str(data["dst"]))


def _manifest_from_dict(data: dict) -> Manifest:
    return Manifest(
        version=int(data["version"]),
        scope=str(data["scope"]),
        ceiling=Visibility(str(data["ceiling"])),
        artifacts=tuple(_artifact_from_dict(a) for a in (data.get("artifacts") or ())),
        claims=tuple(_claim_from_dict(c) for c in (data.get("claims") or ())),
        citations=tuple(_citation_from_dict(c) for c in (data.get("citations") or ())),
        edges=tuple(_edge_from_dict(e) for e in (data.get("edges") or ())),
    )


@router.get("/scopes", operation_id="context_scopes",
            summary="List readable context scopes (host discovery, paged)")
def scopes(
    request: Request,
    kind: str = "",
    cursor: str = "",
    limit: int = 50,
    user: dict = Depends(get_current_user_or_api_key),
):
    from src.domains.context.adapters.scope_directory import InvalidCursor, ScopeDirectory

    uid = str((user or {}).get("id") or "").strip()
    if not uid:
        raise HTTPException(400, detail={"code": 400, "error_code": "IDENTITY_REQUIRED"})
    directory = getattr(request.app.state, "context_scope_directory", None)
    if directory is None:
        directory = ScopeDirectory(_service(request).store)
        request.app.state.context_scope_directory = directory
    service = _service(request)
    principal = _principal(user) if user and user.get("id") else ""
    filter_by = (lambda scope: service.policy.allows_discover_scope(
        Envelope(principal=principal, scope=scope, purpose="scopes",
                 clearance=Visibility.TEAM), scope)) if principal else None
    try:
        items, next_cursor, has_more = directory.list_scopes(
            uid, kind=kind, cursor=cursor, limit=limit, scope_filter=filter_by)
    except InvalidCursor as exc:
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_CURSOR",
                                          "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_SCOPE_KIND",
                                          "message": str(exc)}) from exc
    return {
        "items": items,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


@router.get("/capabilities", operation_id="context_capabilities", summary="Context engine capabilities")
def capabilities(request: Request, user: dict = Depends(get_current_user_or_api_key)):
    caps = _service(request).capabilities()
    return {
        "api_version": caps.api_version,
        "supported_versions": list(caps.supported_versions),
        "hcap": caps.hcap,
        "views": [view.value for view in caps.views],
        "visibilities": [v.value for v in caps.visibilities],
        "max_budget": caps.max_budget,
        "max_search_limit": caps.max_search_limit,
    }


@router.post("/resolve", operation_id="context_resolve", summary="Resolve current published context version")
def resolve(body: ResolveBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "resolve", body.clearance)
    state = service.resolve(env)
    if state is None:
        return {"scope": env.scope, "current_version": None, "ceiling": None}
    session_key = str(user.get("session_key") or "").strip()
    if session_key.startswith("takeover:"):
        session_key = session_key[len("takeover:"):]
    if session_key and state.current_version is not None:
        try:
            from src.domains.runtime.public import pin_task_context_version
            pin_task_context_version(session_key, state.current_version)
        except Exception as exc:
            from src.kernel.config import log
            log.warning(f"context pin task version failed session={session_key}: {exc}")
    return {
        "scope": state.scope,
        "current_version": state.current_version,
        "ceiling": state.ceiling.value,
    }


@router.post("/ceiling", operation_id="context_ceiling_set", summary="Set the scope visibility ceiling")
def ceiling(body: CeilingBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "ceiling", body.clearance)
    try:
        value = Visibility(body.ceiling)
    except ValueError as exc:
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_CEILING"}) from exc
    try:
        changed = service.set_ceiling(env, value)
    except Exception as exc:
        raise _error(exc) from exc
    if not changed:
        raise HTTPException(403, detail={"code": 403, "error_code": "CONTEXT_DENIED"})
    return {"scope": env.scope, "ceiling": value.value}


@router.get("/read", operation_id="context_read", summary="Read one context artifact")
def read(
    scope: str,
    unit_key: str,
    view: str,
    request: Request,
    version: Optional[int] = Query(None),
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "read", clearance)
    if version is None:
        state = service.resolve(env)
        if state is None or state.current_version is None:
            raise HTTPException(404, detail={"code": 404, "error_code": "CONTEXT_NOT_FOUND"})
        version = state.current_version
    result = service.read_with_content(env, int(version), unit_key, view)
    if result is None:
        raise HTTPException(404, detail={"code": 404, "error_code": "CONTEXT_NOT_FOUND"})
    artifact, data = result
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        content = base64.b64encode(data).decode("ascii")
    return {
        "version": int(version),
        "artifact": _artifact_dict(artifact),
        "content": content,
    }


@router.get("/search", operation_id="context_search", summary="Search readable context artifacts",
           description="Returns readable active artifacts at the version, at most one representative "
                       "view per matching unit (summary, overview, index, aggregate, evidence, then "
                       "source) unless q is exactly a unit_key, which returns all views of that unit. "
                       "Omit q to list every readable unit (bounded by limit and max_search_limit). "
                       "q matches a unit_key prefix first, then ranked content terms. "
                       "unit_key_prefix restricts results to unit keys with that prefix (for example "
                       "`issue:` or `knowledge:`).")
def search(
    scope: str,
    request: Request,
    version: Optional[int] = Query(None),
    q: str = "",
    unit_key_prefix: str = "",
    limit: int = Query(20, ge=0),
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "search", clearance)
    if version is None:
        state = service.resolve(env)
        if state is None or state.current_version is None:
            return {"version": None, "items": []}
        version = state.current_version
    try:
        search_filter = SearchFilter(unit_key_prefix=unit_key_prefix) if unit_key_prefix else None
        items = service.search(env, int(version), q, int(limit), filter=search_filter)
    except Exception as exc:
        raise _error(exc) from exc
    return {"version": int(version), "items": [_artifact_dict(a) for a in items]}


@router.get("/assemble", operation_id="context_assemble", summary="Assemble bounded readable context artifacts",
           description="Returns up to budget readable active artifacts in search order; "
                       "no ranking and no synthesis.")
def assemble(
    scope: str,
    request: Request,
    version: Optional[int] = Query(None),
    budget: int = Query(8, ge=0),
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "assemble", clearance)
    if version is None:
        state = service.resolve(env)
        if state is None or state.current_version is None:
            return {"version": None, "items": []}
        version = state.current_version
    try:
        items = service.assemble(env, int(version), int(budget))
    except Exception as exc:
        raise _error(exc) from exc
    return {"version": int(version), "items": [_artifact_dict(a) for a in items]}


@router.get("/navigate", operation_id="context_navigate", summary="Navigate explicit context edges")
def navigate(
    scope: str,
    start: str,
    request: Request,
    version: Optional[int] = Query(None),
    max_hops: int = Query(1, ge=0),
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "navigate", clearance)
    if version is None:
        state = service.resolve(env)
        if state is None or state.current_version is None:
            return {"version": None, "items": []}
        version = state.current_version
    try:
        items = service.navigate(env, int(version), start, int(max_hops))
    except Exception as exc:
        raise _error(exc) from exc
    return {
        "version": int(version),
        "items": [{"unit_key": item.unit_key, "hops": item.hops} for item in items],
    }


@router.get("/cite", operation_id="context_cite", summary="Citations and claims for a context artifact")
def cite(
    scope: str,
    unit_key: str,
    view: str,
    request: Request,
    version: Optional[int] = Query(None),
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "cite", clearance)
    if version is None:
        state = service.resolve(env)
        if state is None or state.current_version is None:
            raise HTTPException(404, detail={"code": 404, "error_code": "CONTEXT_NOT_FOUND"})
        version = state.current_version
    result = service.cite(env, int(version), unit_key, view)
    if result is None:
        raise HTTPException(404, detail={"code": 404, "error_code": "CONTEXT_NOT_FOUND"})
    citations: dict[str, dict] = {}
    items = []
    for item in result:
        items.append({
            "claim": {
                "id": item.claim.id,
                "state": item.claim.state.value,
                "statement": item.claim.statement,
                "evidence": list(item.claim.evidence),
            },
        })
        for citation in item.citations:
            citations.setdefault(citation.id, {
                "id": citation.id,
                "source_ref": citation.source_ref,
                "source_hash": citation.source_hash,
                "verified": citation.verified,
            })
    return {
        "version": int(version),
        "items": items,
        "citations": [citations[cid] for cid in sorted(citations)],
    }


@router.get("/materialize", operation_id="context_materialize", summary="Materialize artifact bytes")
def materialize(
    scope: str,
    unit_key: str,
    view: str,
    content_hash: str,
    request: Request,
    version: Optional[int] = Query(None),
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "materialize", clearance)
    if version is None:
        state = service.resolve(env)
        if state is None or state.current_version is None:
            raise HTTPException(404, detail={"code": 404, "error_code": "CONTEXT_NOT_FOUND"})
        version = state.current_version
    data = service.materialize(env, int(version), unit_key, view, content_hash)
    if data is None:
        raise HTTPException(404, detail={"code": 404, "error_code": "CONTEXT_NOT_FOUND"})
    return Response(content=data, media_type="application/octet-stream")


@router.get("/changes", operation_id="context_changes", summary="List versions after a given version")
def changes(
    scope: str,
    request: Request,
    since_version: int = 0,
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "changes", clearance)
    result = service.changes(env, int(since_version))
    return {
        "scope": result.scope,
        "since_version": result.since_version,
        "versions": list(result.versions),
    }


@router.post("/stage", operation_id="context_stage", summary="Stage content-addressed bytes")
def stage(body: StageBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "stage", body.clearance)
    try:
        staged = service.stage_content(env, _decode_content(body.content, body.encoding))
    except Exception as exc:
        raise _error(exc) from exc
    return {
        "content_hash": staged.content_hash,
        "scope": staged.scope,
        "principal": staged.principal,
        "duplicate": staged.duplicate,
    }


@router.post("/upload", operation_id="context_upload", summary="Upload a document into context")
def upload(body: UploadBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "upload", body.clearance)
    try:
        visibility = Visibility(body.visibility)
    except ValueError as exc:
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_VISIBILITY"}) from exc
    try:
        result = service.upload(
            env,
            _decode_content(body.content, body.encoding),
            body.unit_key,
            body.title,
            visibility,
            idem_key=body.idem_key,
        )
    except Exception as exc:
        raise _error(exc) from exc
    status = _publish_status(result)
    if status != 200:
        raise HTTPException(status, detail={"code": status, **_publish_body(result)})
    return _publish_body(result)


@router.post("/publish", operation_id="context_publish", summary="Publish a manifest (versioned write exit)")
def publish(body: PublishBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "publish", body.clearance)
    try:
        manifest = _manifest_from_dict(body.manifest)
    except Exception as exc:
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_MANIFEST"}) from exc
    result = service.publish(env, body.base, body.idem_key, body.content_hash, manifest)
    status = _publish_status(result)
    if status != 200:
        raise HTTPException(status, detail={"code": status, **_publish_body(result)})
    return _publish_body(result)


@router.post("/retire", operation_id="context_retire", summary="Retire a context unit")
def retire(body: RetireBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "retire", body.clearance)
    result = service.retire(env, body.base, body.idem_key, body.unit_key)
    status = _publish_status(result)
    if status != 200:
        raise HTTPException(status, detail={"code": status, **_publish_body(result)})
    return _publish_body(result)


@router.post("/redact", operation_id="context_redact", summary="Redact a content hash across versions")
def redact(body: RedactBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "redact", body.clearance)
    result = service.redact(env, body.base, body.idem_key, body.content_hash, body.approval_id, body.reason)
    status = _publish_status(result)
    if status != 200:
        raise HTTPException(status, detail={"code": status, **_publish_body(result)})
    return _publish_body(result)


@router.post("/restore-redaction", operation_id="context_restore_redaction", summary="Restore a redacted content hash")
def restore_redaction(body: RestoreBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "restore", body.clearance)
    result = service.restore_redaction(env, body.base, body.idem_key, body.content_hash, body.approval_id, body.reason)
    status = _publish_status(result)
    if status != 200:
        raise HTTPException(status, detail={"code": status, **_publish_body(result)})
    return _publish_body(result)


@router.post("/claim-state", operation_id="context_claim_state", summary="Transition a claim state")
def claim_state(body: ClaimStateBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "claim-state", body.clearance)
    try:
        state = ClaimState(body.state)
    except ValueError as exc:
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_CLAIM_STATE"}) from exc
    result = service.publish_claim_state(
        env,
        body.base,
        body.idem_key,
        body.target_hash or body.content_hash,
        body.claim_id,
        state,
        body.approval_id,
        body.reason,
    )
    status = _publish_status(result)
    if status != 200:
        raise HTTPException(status, detail={"code": status, **_publish_body(result)})
    return _publish_body(result)


@router.post("/approvals/request", operation_id="context_approval_request", summary="Request an approval")
def approval_request(body: ApprovalBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "approval-request", body.clearance)
    approval_id = body.approval_id or service.store.approval_next_id()
    try:
        try:
            action = WriteOp(body.action)
        except ValueError as exc:
            raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_APPROVAL_ACTION"}) from exc
        approval = service.request_approval(env, approval_id, action, body.target_hash)
    except Exception as exc:
        raise _error(exc) from exc
    return {
        "approval_id": approval.id,
        "action": approval.action.value,
        "scope": approval.scope,
        "target_hash": approval.target_hash,
        "requester": approval.requester,
        "approver": approval.approver,
        "state": approval.state.value,
    }


@router.post("/approvals/approve", operation_id="context_approval_approve", summary="Approve an approval")
def approval_approve(body: ApprovalBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "approval-approve", body.clearance)
    try:
        approval = service.approve_approval(env, body.approval_id)
    except Exception as exc:
        raise _error(exc) from exc
    if approval is None:
        raise HTTPException(404, detail={"code": 404, "error_code": "APPROVAL_NOT_FOUND"})
    return {"approval_id": approval.id, "state": approval.state.value, "approver": approval.approver}


@router.post("/approvals/reject", operation_id="context_approval_reject", summary="Reject an approval")
def approval_reject(body: ApprovalBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "approval-reject", body.clearance)
    try:
        approval = service.reject_approval(env, body.approval_id)
    except Exception as exc:
        raise _error(exc) from exc
    if approval is None:
        raise HTTPException(404, detail={"code": 404, "error_code": "APPROVAL_NOT_FOUND"})
    return {"approval_id": approval.id, "state": approval.state.value}


@router.post("/approvals/expire", operation_id="context_approval_expire", summary="Expire an approval")
def approval_expire(body: ApprovalBody, request: Request, user: dict = Depends(get_current_user_or_api_key)):
    service = _service(request)
    env = _envelope(request, user, body.scope, body.purpose or "approval-expire", body.clearance)
    try:
        approval = service.expire_approval(env, body.approval_id)
    except Exception as exc:
        raise _error(exc) from exc
    if approval is None:
        raise HTTPException(404, detail={"code": 404, "error_code": "APPROVAL_NOT_FOUND"})
    return {"approval_id": approval.id, "state": approval.state.value}


@router.get("/audit", operation_id="context_audit_list", summary="List write-attempt audit events")
def audit_list(
    scope: str,
    request: Request,
    limit: int = 100,
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "audit", clearance)
    events = service.audit_list(env, int(limit))
    return {
        "items": [
            {
                "actor": event.actor,
                "action": event.action.value,
                "scope": event.scope,
                "purpose": event.purpose,
                "base_version": event.base_version,
                "new_version": event.new_version,
                "idem_key": event.idem_key,
                "outcome": event.outcome.value,
                "approval_id": event.approval_id,
                "reason": event.reason,
            }
            for event in events
        ]
    }


@router.get("/access", operation_id="context_access_list", summary="List read-access ledger events")
def access_list(
    scope: str,
    request: Request,
    limit: int = 100,
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "access", clearance)
    events = service.access_list(env, int(limit))
    return {
        "items": [
            {
                "actor": event.actor,
                "operation": event.operation.value,
                "scope": event.scope,
                "purpose": event.purpose,
                "version": event.version,
                "outcome": event.outcome.value,
                "unit_key": event.unit_key,
                "view": event.view,
                "query": event.query,
                "result_count": event.result_count,
                "content_hash": event.content_hash,
            }
            for event in events
        ]
    }


@router.get("/verify", operation_id="context_verify", summary="Verify a published version (read-only)")
def verify(
    scope: str,
    version: int,
    request: Request,
    purpose: str = "",
    clearance: str = "team",
    user: dict = Depends(get_current_user_or_api_key),
):
    service = _service(request)
    env = _envelope(request, user, scope, purpose or "verify", clearance)
    report = service.verify(env, int(version))
    return {
        "scope": report.scope,
        "version": report.version,
        "exists": report.exists,
        "well_formed": report.well_formed,
        "manifest_hash_matches": report.manifest_hash_matches,
        "redacted_hashes": list(report.redacted_hashes),
    }
