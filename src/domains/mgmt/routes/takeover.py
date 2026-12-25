
from __future__ import annotations
from src.kernel.audit.decorators import audited

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.api.deps import require_no_session_token, require_user_or_takeover, check_repo_access, check_repo_write_access
from src.kernel.auth_sdk.auth_token import is_takeover_session
from src.kernel.config import log
from src.domains.runtime import public as svc

router = APIRouter(prefix="/api/takeover", tags=["takeover"])


def _not_owner(session_id: str, message: str) -> "svc.TakeoverError":
    return svc.TakeoverError(403, "not_owner", message,
                             {"required_auth": "user", "session_id": session_id})



class StartBody(BaseModel):
    repo_key: str = ""
    owner: str = ""
    repo: str = ""
    issue_number: str = ""
    agent_type: str = ""
    platform: str = ""
    host: str = ""
    client_version: str = ""
    supports: dict = Field(default_factory=dict)
    host_os: str = ""
    host_arch: str = ""
    host_shell: str = ""


class ProgressBody(BaseModel):
    messages: list = Field(default_factory=list)
    summary: str = ""
    generation: int | None = None


class RequestFinishBody(BaseModel):
    summary: str = ""
    evidence: str = ""
    files_written: list = Field(default_factory=list)
    actions: list = Field(default_factory=list)
    artifacts: list = Field(default_factory=list)
    next_step: str = ""
    issue_summary: str = ""
    generation: int | None = None


class AttachBody(BaseModel):
    client_session: str = ""
    host: str = ""
    client_version: str = ""


class FinishBody(BaseModel):
    outcome: str = "completed"
    summary: str = ""
    evidence: str = ""
    files_written: list = Field(default_factory=list)
    handoff: str = "a2a"
    next_agent: str = ""
    actions: list = Field(default_factory=list)
    artifacts: list = Field(default_factory=list)
    issue_summary: str = ""
    generation: int | None = None


class AbortBody(BaseModel):
    redispatch: bool = True
    reason: str = ""



def _repo_key(body: StartBody) -> str:
    rk = (body.repo_key or "").strip()
    if rk:
        return rk if ":" in rk else f"gitcode:{rk}"
    if body.owner and body.repo:
        return f"gitcode:{body.owner}/{body.repo}"
    return ""


def _auth_headers(request: Request) -> dict:
    headers: dict[str, str] = {}
    if request.headers.get("authorization"):
        headers["authorization"] = request.headers["authorization"]
    if request.headers.get("private-token"):
        headers["private-token"] = request.headers["private-token"]
    return headers


def _err(e: svc.TakeoverError) -> JSONResponse:
    body = {"ok": False, "code": e.code, "message": e.message}
    try:
        from src.kernel.config import request_id_var
        body["request_id"] = request_id_var.get() or "-"
    except Exception:
        body["request_id"] = "-"
    body.update(e.extra)
    return JSONResponse(status_code=e.status, content=body)


def _require_user_git_token(user: dict, repo_key: str) -> None:
    from src.api.deps import get_user_token_for_repo
    tok = get_user_token_for_repo(repo_key, str(user.get("username") or ""),
                                  str(user.get("id") or ""))
    if tok:
        return
    _auth = str(user.get("auth_type") or "")
    _raw = str(user.get("token") or "")
    if _auth == "api_key" and not _raw.startswith("grape_"):
        return
    raise svc.TakeoverError(
        424, "TAKEOVER_USER_TOKEN_REQUIRED",
        "接管需要用户本人配置 GitCode token；请先在设置中配置后再发起接管",
        {"repo_key": repo_key, "settings_endpoint": "/api/settings/credentials"})



@router.post("/sessions", operation_id="takeover_start",
             summary="Start takeover (atomic hand-off of a running task)")
@audited
def start_takeover(body: StartBody, request: Request,
                   user: dict = Depends(require_no_session_token)):
    repo_key = _repo_key(body)
    try:
        if not repo_key:
            raise svc.TakeoverError(400, "bad_request", "需要 repo_key 或 owner+repo")
        check_repo_write_access(user, repo_key, "repo.task.cancel")
        _require_user_git_token(user, repo_key)
        res = svc.start_takeover(
            repo_key=repo_key, issue_number=body.issue_number, user=user,
            agent_type=body.agent_type, platform=body.platform, host=body.host,
            client_version=body.client_version, supports=body.supports,
            base_url=str(request.base_url),
            host_os=body.host_os, host_arch=body.host_arch, host_shell=body.host_shell,
        )
    except svc.TakeoverError as e:
        return _err(e)
    sess = res.get("session") or {}
    _bundle = res.get("bundle") or {}
    return {
        "ok": True,
        "takeover_id": sess.get("id") or "",
        "reused": bool(res.get("reused")),
        "bundle": _bundle,
        "warnings": _bundle.get("warnings") or [],
        "warning_details": _bundle.get("warning_details") or {},
        "cancel_ok": res.get("cancel_ok", True),
        "cancel_error": res.get("cancel_error", ""),
        "mark_status": res.get("mark_status", ""),
    }


@router.get("/sessions", operation_id="takeover_list",
            summary="List takeover sessions for a repo/issue (active by default)")
def list_takeovers(repo_key: str, issue_id: str = "", status: str = "active", limit: int = 20,
                   user: dict = Depends(require_no_session_token)):
    try:
        check_repo_access(user, repo_key)
        rows = svc.list_takeovers(repo_key, issue_id=issue_id, status=status, limit=limit)
        counts = svc.skipped_dispatch_counts(rows)
        for row, _skipped in zip(rows, counts):
            row["skipped_dispatches"] = _skipped
            row["skipped_message"] = svc.skipped_dispatch_message(_skipped)
        return {"ok": True, "sessions": rows}
    except svc.TakeoverError as e:
        return _err(e)


@router.get("/sessions/{session_id}", operation_id="takeover_get",
            summary="Get takeover session (optionally renew token)")
def get_takeover(session_id: str, renew: int = 0,
                 user: dict = Depends(require_user_or_takeover)):
    try:
        sess = svc.get_session(session_id)
        if not sess:
            raise svc.TakeoverError(404, "not_found", "接管会话不存在")
        if is_takeover_session(user):
            from src.kernel.auth_sdk.auth_token import takeover_session_key as _tko_key
            if str(user.get("session_key") or "") != _tko_key(sess.get("task_id") or ""):
                raise _not_owner(session_id, "该接管 token 不属于此会话")
        elif not svc.same_user(sess.get("user_id"), user):
            raise _not_owner(session_id, "该接管会话不属于当前用户")
        _lease = svc.renew_takeover_lease(sess) or {}
        if _lease:
            sess = {**sess, **_lease}
        _skipped = svc.skipped_dispatch_count(sess)
        _sess_view = {k: v for k, v in sess.items() if k != "bundle_json"}
        _sess_view["skipped_dispatches"] = _skipped
        out = {"ok": True, "session": _sess_view,
               "bundle": json.loads(sess.get("bundle_json") or "{}") if sess.get("bundle_json") else None,
               "token_expires_at": sess.get("token_expires_at") or 0,
               "lease_expires_at": sess.get("lease_expires_at") or 0,
               "last_heartbeat_at": sess.get("last_heartbeat_at") or 0,
               "generation": sess.get("generation") or 0,
               "skipped_dispatches": _skipped,
               "skipped_message": svc.skipped_dispatch_message(_skipped)}
        if renew:
            if is_takeover_session(user):
                out["renew_supported"] = False
                out["renew_message"] = "接管 token（tko_）不可续期，续期只能用用户凭据调用"
            else:
                out["renew"] = svc.renew_takeover_session(session_id=session_id, user=user)
                out["renew_supported"] = True
        return out
    except svc.TakeoverError as e:
        return _err(e)


@router.post("/sessions/{session_id}/progress", operation_id="takeover_progress",
             summary="Report progress from the local session (written to task_messages)")
@audited
def takeover_progress(session_id: str, body: ProgressBody,
                      user: dict = Depends(require_user_or_takeover)):
    try:
        sess = svc.get_session(session_id)
        if not sess:
            raise svc.TakeoverError(404, "not_found", "接管会话不存在")
        if is_takeover_session(user):
            from src.kernel.auth_sdk.auth_token import takeover_session_key as _tko_key
            if str(user.get("session_key") or "") != _tko_key(sess.get("task_id") or ""):
                raise svc.TakeoverError(403, "not_owner", "该接管 token 不属于此会话")
        elif not svc.same_user(sess.get("user_id"), user):
            raise svc.TakeoverError(403, "not_owner", "该接管会话不属于当前用户")
        svc.assert_run_generation(sess, body.generation)
        if sess.get("status") != svc.takeover_active_status():
            raise svc.TakeoverError(409, "not_active", f"接管会话已结束（{sess.get('status')}）")
        if int(sess.get("finish_requested_at") or 0) > 0:
            raise svc.TakeoverError(409, "finish_pending",
                                    "已完成申请，等待用户确认；确认前不能再写进展")
        res = svc.append_takeover_messages(task_id=sess.get("task_id") or "",
                                           entries=body.messages,
                                           actor=user.get("username") or str(user.get("id") or "user"))
        try:
            from src.domains.runtime import public as _rt_takeover
            _rt_takeover.takeover_touch_updated_at_any(session_id, svc.now_iso())
        except Exception as _e:
            log.warning(f"takeover progress: touch updated_at failed: {_e}")
        _lease = svc.renew_takeover_lease(sess) or {}
        if body.summary:
            log.info(f"takeover {session_id} progress: {body.summary[:160]}")
        _renew = {}
        try:
            _renew = svc.renew_takeover_session(session_id=session_id, user=user) or {}
        except Exception as _e:
            log.warning(f"takeover progress: auto renew failed: {_e}")
        return {"ok": True, **res, **({"lease": _lease} if _lease else {}),
                **({"renew": _renew} if _renew else {})}
    except svc.TakeoverError as e:
        return _err(e)


@router.post("/sessions/{session_id}/attach", operation_id="takeover_attach",
             summary="Attach the local session id (so the panel can jump back to it)")
@audited
def takeover_attach(session_id: str, body: "AttachBody",
                    user: dict = Depends(require_no_session_token)):
    try:
        res = svc.attach_client_session(session_id=session_id, user=user,
                                        client_session=body.client_session, host=body.host,
                                        client_version=body.client_version)
        return {"ok": True, **res}
    except svc.TakeoverError as e:
        return _err(e)


@router.post("/sessions/{session_id}/request-finish", operation_id="takeover_request_finish",
             summary="Local agent reports completion (content only; user still confirms the hand-off)")
@audited
def takeover_request_finish(session_id: str, body: RequestFinishBody,
                            user: dict = Depends(require_user_or_takeover)):
    try:
        res = svc.request_finish(session_id=session_id, user=user, summary=body.summary,
                                 evidence=body.evidence, files_written=body.files_written,
                                 actions=body.actions, artifacts=body.artifacts,
                                 next_step=body.next_step, issue_summary=body.issue_summary,
                                 generation=body.generation)
        return {"ok": True, **res}
    except svc.TakeoverError as e:
        return _err(e)


@router.post("/sessions/{session_id}/finish", operation_id="takeover_finish",
             summary="Finish the taken-over node (event finalize + stage advance + optional handoff)")
@audited
def takeover_finish(session_id: str, body: FinishBody, request: Request,
                    user: dict = Depends(require_no_session_token)):
    try:
        res = svc.finish_takeover(
            session_id=session_id, user=user, outcome=body.outcome, summary=body.summary,
            evidence=body.evidence, files_written=body.files_written,
            handoff=body.handoff, next_agent=body.next_agent,
            actions=body.actions, artifacts=body.artifacts, issue_summary=body.issue_summary,
            generation=body.generation,
            auth_headers=_auth_headers(request),
            base_url=str(request.base_url),
        )
        return {"ok": True, **res}
    except svc.TakeoverError as e:
        return _err(e)


@router.post("/sessions/{session_id}/abort", operation_id="takeover_abort",
             summary="Abort takeover (stop only; never re-dispatch the same node)")
@audited
def takeover_abort(session_id: str, body: AbortBody,
                   user: dict = Depends(require_no_session_token)):
    try:
        res = svc.abort_takeover(session_id=session_id, user=user, reason=body.reason,
                                 redispatch=bool(getattr(body, 'redispatch', True)))
        return {"ok": True, **res}
    except svc.TakeoverError as e:
        return _err(e)
