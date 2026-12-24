from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from src.api.deps import require_no_session_token_or_admin
from src.api.grape_context_wiring import get_service
from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.domain.errors import ConflictError, ValidationError
from src.domains.grape_context.public.service import normalize_target_key
from src.kernel.config import log
from src.kernel.repo_key import repo_key_candidates, repo_key_casefold

router = APIRouter(prefix="/api/grape-context", tags=["grape-context"])


class TargetBody(BaseModel):
    enabled: bool = True
    sources: list[dict] = []
    base_branch: str | None = None


class RefreshBody(BaseModel):
    target_key: str
    kind: str = "issue"
    unit_key: str
    force: bool = False


class AggregateBody(BaseModel):
    target_key: str | None = None
    kind: str | None = None


class EvolutionBody(BaseModel):
    target_key: str
    change: dict | None = None


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, ValidationError):
        return HTTPException(status_code=400, detail={
            "code": 400, "message": sanitize_error(exc)})
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=409, detail={
            "code": 409, "message": sanitize_error(exc)})
    return HTTPException(status_code=500, detail={
        "code": 500, "message": sanitize_error(exc)})


def _is_admin(user: dict) -> bool:
    return (str(user.get("token_type") or "") == "admin"
            or bool(user.get("is_platform_admin"))
            or str(user.get("role") or "") == "admin")


def _require_admin(user: dict) -> None:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "ADMIN_ONLY",
            "message": "Admin credentials required"})


def _repo_accessible(user: dict, repo_key: str) -> bool:
    if _is_admin(user):
        return True
    uid = str(user.get("id") or "")
    if not uid or not repo_key:
        return False
    try:
        from src.domains.mgmt.public import get_managed_repos

        candidates = {repo_key_casefold(c) for c in repo_key_candidates(repo_key)}
        repos = get_managed_repos(uid)
    except Exception:
        return False
    return any(
        repo_key_casefold(str(item.get("repo_key") or "")) in candidates
        for item in repos or [] if isinstance(item, dict))


def _binding_repo_keys(sources: list | None) -> list[str]:
    keys: list[str] = []
    for item in sources or []:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip()
        owner = str(item.get("owner") or "").strip()
        repo = str(item.get("repo") or "").strip()
        if provider and owner and repo:
            keys.append(f"{provider}:{owner}/{repo}")
    return keys


def _require_repo_access(user: dict, repo_key: str) -> None:
    if not _repo_accessible(user, repo_key):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "REPO_ACCESS_DENIED",
            "message": "No access to repository"})


def _normalize(target_key: str) -> str:
    try:
        return normalize_target_key(target_key)
    except ValidationError as exc:
        raise _err(exc) from exc


def _require_target_access(user: dict, target_key: str,
                           new_sources: list | None = None) -> str:
    normalized = _normalize(target_key)
    _require_repo_access(user, normalized)
    for repo_key in _binding_repo_keys(new_sources):
        _require_repo_access(user, repo_key)
    target = get_service().get_target(normalized)
    if target is not None:
        for repo_key in _binding_repo_keys(target.get("sources")):
            _require_repo_access(user, repo_key)
    return normalized


def _audit(request: Request, user: dict, event_type: str, *, action: str,
           target_key: str = "", result: str = "ok",
           detail: dict | None = None) -> None:
    try:
        from src.domains.mgmt.public import log_audit

        actor = str(user.get("id") or "0")
        ip = ""
        if request is not None and getattr(request, "client", None):
            ip = request.client.host or ""
        payload = {
            "actor": str(user.get("username") or actor),
            "auth_type": str(user.get("token_type") or user.get("auth_type") or ""),
            "target_key": target_key,
            "action": action,
            "result": result,
        }
        if detail:
            payload.update(detail)
        log_audit(event_type, user_id=actor, operator_id=actor, ip=ip, detail=payload)
    except Exception as exc:
        log.warning(f"grape-context audit write failed: {sanitize_error(exc)}")


@router.get("/targets", operation_id="grape_context_targets_list",
            summary="List grape-context targets")
def list_targets(user: dict = Depends(require_no_session_token_or_admin)):
    targets = get_service().list_targets()
    if not _is_admin(user):
        targets = [
            item for item in targets
            if _repo_accessible(user, str(item.get("target_key") or ""))
            and all(_repo_accessible(user, key)
                    for key in _binding_repo_keys(item.get("sources")))
        ]
    return {"targets": targets}


@router.get("/targets/{target_key:path}", operation_id="grape_context_target_get",
            summary="Get grape-context target")
def get_target(target_key: str,
               user: dict = Depends(require_no_session_token_or_admin)):
    normalized = _normalize(target_key)
    _require_repo_access(user, normalized)
    target = get_service().get_target(normalized)
    if target is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "target not found"})
    for repo_key in _binding_repo_keys(target.get("sources")):
        _require_repo_access(user, repo_key)
    return target


@router.put("/targets/{target_key:path}", operation_id="grape_context_target_put",
            summary="Configure grape-context target")
@audited
def put_target(target_key: str, body: TargetBody, request: Request,
               user: dict = Depends(require_no_session_token_or_admin)):
    normalized = _require_target_access(user, target_key, body.sources)
    detail = {
        "enabled": bool(body.enabled),
        "base_branch": sanitize_error(body.base_branch or "", 255),
        "source_count": len(body.sources),
        "short_names": [sanitize_error(str(s.get("short_name") or ""), 64)
                        for s in body.sources[:50] if isinstance(s, dict)],
    }
    try:
        result = get_service().update_target(
            normalized, body.enabled, body.sources, body.base_branch)
    except Exception as exc:
        err = _err(exc)
        _audit(request, user, "grape_context_target_update",
               action="update_target", target_key=normalized,
               result="failed", detail={**detail, "error": sanitize_error(exc)})
        raise err from exc
    _audit(request, user, "grape_context_target_update",
           action="update_target", target_key=normalized, detail=detail)
    return result


@router.post("/units/refresh", operation_id="grape_context_unit_refresh",
             summary="Refresh one grape-context unit")
@audited
def refresh_unit(body: RefreshBody, request: Request,
                 user: dict = Depends(require_no_session_token_or_admin)):
    normalized = _require_target_access(user, body.target_key)
    detail = {
        "kind": body.kind,
        "unit_key": body.unit_key,
        "force": bool(body.force),
    }
    try:
        result = get_service().refresh_unit(
            normalized, body.kind, body.unit_key, force=body.force)
    except Exception as exc:
        err = _err(exc)
        _audit(request, user, "grape_context_unit_refresh",
               action="refresh_unit", target_key=normalized,
               result="failed", detail={**detail, "error": sanitize_error(exc)})
        raise err from exc
    _audit(request, user, "grape_context_unit_refresh",
           action="refresh_unit", target_key=normalized,
           detail={**detail, "accepted": bool(result.get("accepted"))})
    return result


@router.post("/due-scan", operation_id="grape_context_due_scan",
             summary="Request a grape-context due scan", status_code=202)
@audited
def due_scan(request: Request,
             user: dict = Depends(require_no_session_token_or_admin)):
    _require_admin(user)
    try:
        scheduled = bool(get_service().trigger_due_scan())
    except Exception as exc:
        err = _err(exc)
        _audit(request, user, "grape_context_due_scan",
               action="due_scan", result="failed",
               detail={"error": sanitize_error(exc)})
        raise err from exc
    _audit(request, user, "grape_context_due_scan",
           action="due_scan", detail={"scheduled": scheduled})
    return {"accepted": True, "scheduled": scheduled}


@router.post("/consolidate", operation_id="grape_context_consolidate",
             summary="Request grape-context consolidation", status_code=202)
@audited
def consolidate(body: AggregateBody, request: Request,
                user: dict = Depends(require_no_session_token_or_admin)):
    if body.target_key:
        target_key = _require_target_access(user, body.target_key)
    else:
        _require_admin(user)
        target_key = None
    detail = {"kind": body.kind}
    try:
        result = get_service().request_consolidate(target_key, body.kind)
    except Exception as exc:
        err = _err(exc)
        _audit(request, user, "grape_context_consolidate",
               action="consolidate", target_key=target_key or "",
               result="failed", detail={**detail, "error": sanitize_error(exc)})
        raise err from exc
    _audit(request, user, "grape_context_consolidate",
           action="consolidate", target_key=target_key or "",
           detail={**detail, "requested": int(result.get("requested") or 0)})
    return result


@router.post("/governance/inspect", operation_id="grape_context_governance_inspect",
             summary="Request a grape-context governance inspection", status_code=202)
@audited
def inspect_governance(body: AggregateBody, request: Request,
                       user: dict = Depends(require_no_session_token_or_admin)):
    if body.target_key:
        target_key = _require_target_access(user, body.target_key)
    else:
        _require_admin(user)
        target_key = None
    try:
        scheduled = bool(get_service().trigger_governance_inspect(target_key))
    except Exception as exc:
        err = _err(exc)
        _audit(request, user, "grape_context_governance_inspect",
               action="inspect_governance", target_key=target_key or "",
               result="failed", detail={"error": sanitize_error(exc)})
        raise err from exc
    _audit(request, user, "grape_context_governance_inspect",
           action="inspect_governance", target_key=target_key or "",
           detail={"scheduled": scheduled})
    return {"accepted": True, "target_key": target_key or "", "scheduled": scheduled}


@router.post("/evolution/decide", operation_id="grape_context_evolution_decide",
             summary="Decide grape-context evolution action")
@audited
def decide_evolution(body: EvolutionBody, request: Request,
                     user: dict = Depends(require_no_session_token_or_admin)):
    target_key = _require_target_access(user, body.target_key)
    try:
        result = get_service().decide_evolution(target_key, body.change)
    except Exception as exc:
        err = _err(exc)
        _audit(request, user, "grape_context_evolution_decide",
               action="decide_evolution", target_key=target_key,
               result="failed", detail={"error": sanitize_error(exc)})
        raise err from exc
    detail = {
        "decision": str(result.get("action") or ""),
        "reason": str(result.get("reason") or ""),
        "enqueued": int(result.get("enqueued") or 0),
    }
    _audit(request, user, "grape_context_evolution_decide",
           action="decide_evolution", target_key=target_key,
           detail=detail, result=str(result.get("action") or "ok"))
    return result
