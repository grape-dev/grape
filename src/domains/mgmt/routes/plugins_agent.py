from src.kernel.audit.decorators import audited
import logging

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from src.api.deps import get_current_user_or_api_key
from src.api.auth_caps import is_worker_session, is_repo_session
from src.api.errors import (ERROR_NOT_IMPLEMENTED, NOT_IMPLEMENTED, api_error)

logger = logging.getLogger(__name__)

_UNIMPLEMENTED_WARNED: set = set()
_UNIMPLEMENTED_WARN_CAP = 256

router = APIRouter(prefix="/api/plugins/agent", tags=["plugins"])

RESULT_SUBMITTED = "submitted"
RESULT_DEGRADED = "degraded"


class MissingPluginItem(BaseModel):
    name: str = ""
    reason: str = ""
    version: str = ""


class ReportMissingBody(BaseModel):
    missing: list[MissingPluginItem] = []
    task_ref: str = ""
    repo_key: str = ""
    agent_type: str = ""
    runtime_id: int = 0


def _resolve_scope(user: dict, body_repo_key: str = "", body_agent_type: str = "") -> tuple:
    if is_worker_session(user):
        return (user.get("repo_key") or "", user.get("agent_type") or "")
    repo_key = body_repo_key or ""
    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key)
    return (repo_key, body_agent_type or "")


@router.post("/report-missing", operation_id="plugins_agent_report_missing",
             summary="Report missing plugins (agent negotiation)",
             description=(
                 "D1-a missing-plugin negotiation for the executing agent: reports required "
                 "but uninstalled plugins with suggested install items. Enqueues into the "
                 "unified plugin confirmation queue (source=agent_report); degrades to a "
                 "comment-channel payload when the queue is unavailable. Always 200 - never "
                 "blocks the task core path. Session-token requests are repo/agent scoped by "
                 "the token itself."))
@audited
def report_missing(body: ReportMissingBody, user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.insight.observability import PLUGIN_MISSING_REPORT
    from src.domains.runtime.engine.plugin_state import collect_plugin_capabilities
    from src.domains.runtime.engine.plugin_negotiation import (
        build_missing_plugin_report, build_install_request, submit_install_request,
        render_negotiation_comment)

    repo_key, agent_type = _resolve_scope(user, body.repo_key, body.agent_type)
    required = [{"name": m.name, "reason": m.reason, "version": m.version}
                for m in body.missing if (m.name or "").strip()]
    installed = collect_plugin_capabilities(
        repo_key, runtime_id=body.runtime_id, user_id=str(user.get("id") or ""))
    report = build_missing_plugin_report(required, installed=installed, task_ref=body.task_ref)
    request = build_install_request(report, task_ref=body.task_ref)
    submit = submit_install_request(request, repo_key=repo_key, agent_type=agent_type,
                                    runtime_id=body.runtime_id)
    out = {"report": report, "request": request, "submit": submit,
           "repo_key": repo_key, "agent_type": agent_type}
    result = RESULT_SUBMITTED if submit.get("submitted") else RESULT_DEGRADED
    PLUGIN_MISSING_REPORT.labels(result=result).inc()
    if not submit.get("submitted"):
        out["degraded_comment"] = render_negotiation_comment(report, request)
        logger.warning(
            "plugin report-missing degraded (result=%s channel=%s task_ref=%s repo_key=%s "
            "agent_type=%s missing=%d)",
            result, submit.get("channel"), body.task_ref, repo_key, agent_type,
            len(report.get("missing") or []))
    return out


@router.get("/installed", operation_id="plugins_agent_installed",
            summary="Current installed plugin capabilities (agent refresh)",
            description=(
                 "Returns the currently available plugin capability list (B5-materialized "
                 "state, degrade-first). Used by the agent to refresh capabilities within "
                 "the same task after a confirmed install: pass refresh=true to bypass the "
                 "TTL cache and read the latest materialized state; default uses the TTL "
                 "cache. Session-token requests are repo-scoped by the token itself."))
def installed_plugins(repo_key: str = "", runtime_id: int = 0, scene_id: str = "",
                      refresh: bool = False,
                      user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.engine.plugin_state import (
        collect_plugin_capabilities, invalidate_plugin_cache)
    repo_key, _agent_type = _resolve_scope(user, repo_key)
    if refresh or is_repo_session(user):
        invalidate_plugin_cache()
    plugins = collect_plugin_capabilities(
        repo_key, runtime_id=runtime_id, scene_id=scene_id,
        user_id=str(user.get("id") or ""))
    return {"repo_key": repo_key, "plugins": plugins, "count": len(plugins)}


@router.get("/capabilities", include_in_schema=False)
def plugin_agent_capability(request: Request):
    from src.api.openapi import plugin_agent_capabilities
    return plugin_agent_capabilities(request.app)



_UNIMPLEMENTED_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


@router.api_route("/{rest:path}", methods=_UNIMPLEMENTED_METHODS,
                  include_in_schema=False)
def unimplemented_plugin_agent_operation(rest: str, request: Request):
    from src.domains.insight.observability import PLUGIN_AGENT_UNIMPLEMENTED
    method = (request.method or "").upper()
    path = request.url.path
    PLUGIN_AGENT_UNIMPLEMENTED.labels(method=method).inc()
    key = (method, path)
    if key not in _UNIMPLEMENTED_WARNED and len(_UNIMPLEMENTED_WARNED) < _UNIMPLEMENTED_WARN_CAP:
        _UNIMPLEMENTED_WARNED.add(key)
        logger.warning(
            "plugin agent endpoint not implemented (method=%s path=%s) -> 501 NOT_IMPLEMENTED",
            method, path)
    else:
        logger.debug(
            "plugin agent endpoint not implemented (method=%s path=%s) -> 501 NOT_IMPLEMENTED",
            method, path)
    raise api_error(
        NOT_IMPLEMENTED,
        (f"Plugin agent endpoint {method} {path} is not implemented by this server build. "
         "Query GET /api/plugins/agent/capabilities for capability before calling; treat "
         "404/405/501 as 'plugin agent unsupported' and do not retry."),
        error_code=ERROR_NOT_IMPLEMENTED)
