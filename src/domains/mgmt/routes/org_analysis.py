"""组织仓库 AI 分析与输出分支相关 API。"""
from __future__ import annotations
from src.kernel.audit.decorators import audited

import hashlib
import json

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from src.api.deps import require_no_session_token, require_org_api_user
from src.api.auth_caps import is_worker_session
from src.domains.mgmt import org_analysis as service
from src.domains.mgmt.auth.audit import log_audit
from src.domains.mgmt.routes.org_repos import (
    _error,
    _require_admin,
    _require_member,
    _require_team_org,
)

router = APIRouter(prefix="/api/orgs", tags=["orgs"])


def _require_org_actor(user: dict, org_id: str) -> None:
    """JWT/API Key 走成员校验；worker session token 按其 repo 作用域校验组织归属。

    Autopilot 分析任务用 session token 回调；token 的 repo_key 是组织仓库，
    只要该仓库属于目标组织即可代表组织级分析任务，避免要求 user_id 恰好是成员。
    """
    if is_worker_session(user):
        rk = str(user.get("repo_key") or "")
        if not rk:
            raise _error(403, "PERMISSION_DENIED", "session token has no repository scope")
        from src.domains.mgmt.user.org_db import list_org_repos

        if not any(str(r.get("repo_key") or "") == rk for r in list_org_repos(org_id) or []):
            raise _error(403, "PERMISSION_DENIED", "session token repository is not linked to this organization")
        return
    _require_member(user["id"], org_id)


class AIResultBody(BaseModel):
    result: dict = Field(default_factory=dict)
    engine_id: int = 0
    source_commit: str = ""


class RunAnalysisBody(BaseModel):
    mode: str = "all"
    repo_key: str = ""


@router.get("/{org_id}/repo-analysis/targets",
            operation_id="org_repo_analysis_targets",
            summary="List AI analysis target repositories")
def targets(org_id: str, mode: str = "all", repo_key: str = "",
            user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_org_actor(user, org_id)
    return {"org_id": org_id, "mode": mode,
            "repos": service.analysis_targets(org_id, mode=mode, repo_key=repo_key)}


@router.get("/{org_id}/repo-analysis/context/{repo_key:path}",
            operation_id="org_repo_analysis_context",
            summary="Build AI analysis context for one repository")
def context(org_id: str, repo_key: str,
            user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_org_actor(user, org_id)
    data = service.context_for_repo(org_id, repo_key)
    if not data:
        raise _error(404, "REPO_NOT_IN_ORG", "Repository is not linked to this organization")
    return data


@router.post("/{org_id}/repo-map/{repo_key:path}/ai-result",
             operation_id="org_repo_map_ai_result",
             summary="Save AI repository analysis result")
@audited
def save_ai_result(org_id: str, repo_key: str, body: AIResultBody,
                   user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_org_actor(user, org_id)
    result = body.result
    if not isinstance(result, dict) or not result:
        raise _error(400, "INVALID_RESULT", "result JSON object is required")
    raw = json.dumps(result, ensure_ascii=False)
    if len(raw.encode("utf-8")) > 256 * 1024:
        raise _error(400, "RESULT_TOO_LARGE", "analysis result exceeds 256KB")
    result_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    saved = service.save_result(
        org_id, repo_key, result,
        engine_id=int(body.engine_id or 0),
        source_commit=str(body.source_commit or ""),
        triggered_by="worker",
        result_hash=result_hash,
    )
    if not saved:
        raise _error(404, "REPO_MAP_NOT_FOUND", "Repository map target not found")
    # C3：分析结果回写必须留痕（旧 /repo-map/analyze 端点有审计，AI 结果端点不得回退）。
    # worker session token 的 user["id"] 是任务创建者，operator 取该值。
    log_audit(
        "org_repo_ai_result",
        user_id=str(user.get("id") or 0),
        operator_id=str(user.get("id") or 0),
        detail={"org_id": org_id, "repo_key": repo_key, "trigger": "worker",
                "engine_id": int(body.engine_id or 0), "result_hash": result_hash},
    )
    return {"ok": True, "repo_key": repo_key, "confidence": saved.get("confidence"),
            "analyzed_at": saved.get("analyzed_at"), "result_hash": result_hash}


@router.get("/{org_id}/repo-analysis/docs",
            operation_id="org_repo_analysis_docs",
            summary="Read AI analysis documents for dispatch")
def docs(org_id: str, user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_org_actor(user, org_id)
    return service.analysis_docs(org_id)


@router.post("/{org_id}/repo-analysis/run",
             operation_id="org_repo_analysis_run",
             summary="Trigger AI analysis (manual)")
@audited
def run_analysis(org_id: str, body: RunAnalysisBody,
                 user: dict = Depends(require_no_session_token)):
    org = _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    from src.domains.mgmt.org_provision import org_hub_capabilities

    if org_hub_capabilities(org).get("upgrade_required"):
        raise _error(409, "ORG_HUB_MISSING",
                     "Organization has not been upgraded; provision its organization repository first")
    mode = (body.mode or "all").strip().lower()
    if mode == "single":
        if not body.repo_key:
            raise _error(400, "INVALID_TARGET", "repo_key is required for single mode")
        result = service.request_repo_analysis(
            org_id, body.repo_key, trigger="manual", actor_id=user["id"])
    else:
        result = service.request_all_analysis(org_id, trigger="manual", actor_id=user["id"])
    # C3：手动触发分析留痕（组织仓库地图旧端点同口径）。
    log_audit(
        "org_repo_analysis_run",
        user_id=str(user["id"]), operator_id=str(user["id"]),
        detail={"org_id": org_id, "mode": mode, "repo_key": body.repo_key,
                "trigger": "manual"},
    )
    return result


@router.get("/{org_id}/repo-analysis/status",
            operation_id="org_repo_analysis_status",
            summary="Get AI analysis status")
def status(org_id: str, repo_key: str = "",
           user: dict = Depends(require_org_api_user)):
    _require_team_org(org_id)
    _require_org_actor(user, org_id)
    if repo_key:
        return {"repo_key": repo_key, "status": service.status_for_repo(org_id, repo_key)}
    return {"org_id": org_id, "automation": service.automation_task(org_id)}


@router.post("/{org_id}/repo-analysis/automation/ensure",
             operation_id="org_repo_analysis_automation_ensure",
             summary="Ensure the daily analysis automation task")
@audited
def ensure_automation(org_id: str, user: dict = Depends(require_no_session_token)):
    _require_team_org(org_id)
    _require_admin(user["id"], org_id)
    result = service.ensure_analysis_automation(org_id, actor_id=user["id"])
    # C3：开启每日自动分析留痕。
    log_audit(
        "org_repo_analysis_automation_ensure",
        user_id=str(user["id"]), operator_id=str(user["id"]),
        detail={"org_id": org_id, "trigger": "manual"},
    )
    return result
