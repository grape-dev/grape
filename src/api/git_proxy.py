from __future__ import annotations
from src.kernel.audit.decorators import audited

import asyncio
import base64
import re
from typing import AsyncIterator

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from src.api.git_repo_api import _repo_token
from src.api.auth_caps import SESSION_TOKEN, TAKEOVER
from src.domains.mgmt.git_credential_grant import (
    GIT_CREDENTIAL_PREFIX,
    inspect_git_credential,
    session_repo_for_grant,
    verify_git_credential_for_repo,
)
from src.domains.runtime.public import clone_auth_header, clone_url
from src.kernel.auth_sdk.auth_token import (
    SESSION_TOKEN_PREFIX,
    TAKEOVER_TOKEN_PREFIX,
    verify_session_token,
    verify_takeover_token,
)
from src.kernel.config import log
from src.kernel.credential_errors import classify_failure_layer
from src.kernel.repo_archive import (
    FAILURE_LAYER_GIT_PROXY,
    build_error_payload,
    classify as _archive_reason,
)
from src.kernel.repo_key import parse_repo_key, to_repo_key
from src.kernel.vcs_token_metrics import record_auth_failure_safe as _record_vcs_auth_failure
from src.kernel.subgroup_routing import add_subgroup_routes

router = APIRouter(prefix="/api/git-proxy", tags=["git-proxy"])

_UPSTREAM_TRANSPORT: httpx.AsyncBaseTransport | None = None

_SERVICE_RE = re.compile(r"^git-(upload|receive)-pack$")
_MAX_TIMEOUT = 600.0


def _basic_password(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        return ""
    try:
        raw = base64.b64decode(auth.split(" ", 1)[1].strip(), validate=True).decode("utf-8")
    except Exception:
        return ""
    _user, _sep, password = raw.partition(":")
    return password.strip()


def _user_from_token(token: str) -> dict:
    if token.startswith(TAKEOVER_TOKEN_PREFIX):
        info = verify_takeover_token(token)
        if not info:
            _record_vcs_auth_failure("cli_session", 401)
            raise HTTPException(status_code=401, detail={
                "code": 401, "error_code": "TAKEOVER_TOKEN_INVALID",
                "message": "Invalid or expired takeover token"})
        return {
            "id": info["user_id"], "username": "", "token": token,
            "token_type": TAKEOVER, "auth_type": TAKEOVER,
            "session_kind": "takeover",
            "session_key": info["session_key"], "repo_key": info["repo_key"],
            "agent_type": info["agent_type"],
        }
    if token.startswith(SESSION_TOKEN_PREFIX):
        info = verify_session_token(token)
        if not info:
            _record_vcs_auth_failure("cli_session", 401)
            raise HTTPException(status_code=401, detail={
                "code": 401, "error_code": "SESSION_TOKEN_INVALID",
                "message": "Invalid or expired session token"})
        return {
            "id": info["user_id"], "username": "", "token": token,
            "token_type": SESSION_TOKEN, "auth_type": SESSION_TOKEN,
            "session_kind": "worker",
            "session_key": info["session_key"], "repo_key": info["repo_key"],
            "agent_type": info["agent_type"],
        }
    _record_vcs_auth_failure("other", 401)
    raise HTTPException(status_code=401, detail={
        "code": 401, "error_code": "NOT_LOGGED_IN",
        "message": "Git proxy requires a tko_/tk_ session token in Basic Auth"})


def _grant_error(state: dict) -> HTTPException:
    status = str(state.get("status") or "")
    if status == "expired":
        _record_vcs_auth_failure("askpass_short", 401)
        return HTTPException(status_code=401, detail={
            "code": 401, "error_code": "GIT_CREDENTIAL_EXPIRED",
            "message": "One-shot git credential expired (past expires_in); request a new one"})
    if status == "repo_mismatch":
        _record_vcs_auth_failure("askpass_short", 403)
        return HTTPException(status_code=403, detail={
            "code": 403, "error_code": "GIT_CREDENTIAL_REPO_MISMATCH",
            "message": "One-shot git credential is bound to a different repository"})
    _record_vcs_auth_failure("askpass_short", 401)
    return HTTPException(status_code=401, detail={
        "code": 401, "error_code": "GIT_CREDENTIAL_INVALID",
        "message": "Invalid or unknown one-shot git credential; request a new one"})


def _grant_user(info: dict) -> dict:
    orig_key = str(info.get("task_session_key") or "")
    session_repo = session_repo_for_grant(orig_key)
    return {
        "id": info.get("user_id") or 0, "username": "", "token": "",
        "token_type": SESSION_TOKEN, "auth_type": SESSION_TOKEN,
        "session_kind": "worker", "session_key": orig_key,
        "repo_key": session_repo or str(info.get("repo_key") or ""),
        "agent_type": str(info.get("agent_type") or "worker"),
    }


def _repo_from_path(owner: str, repo: str, user: dict) -> tuple[str, str, str]:
    _repo = str(repo or "")
    if _repo.endswith(".git"):
        _repo = _repo[:-4]
    _owner = str(owner or "")
    _provider = ""
    if ":" in _owner:
        _provider, _owner = _owner.split(":", 1)
    if not _provider:
        _provider = parse_repo_key(str(user.get("repo_key") or ""))[0] or "gitcode"
    if not _owner or not _repo:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "INVALID_REPO_FULL_NAME",
            "message": "owner/repo 不能为空"})
    return _provider, _owner, _repo


def _upstream_headers(request: Request, repo_key: str, token: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in request.headers.items():
        _k = k.lower()
        if _k in ("host", "authorization", "connection"):
            continue
        headers[k] = v
    headers["accept-encoding"] = "identity"
    if token:
        headers["authorization"] = clone_auth_header(repo_key, token)
    return headers


def _response_headers(resp: httpx.Response) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in resp.headers.items():
        _k = k.lower()
        if _k in ("content-length", "transfer-encoding", "connection"):
            continue
        out[k] = v
    return out


def _audit_access(user: dict, repo_key: str, request: Request, status: int) -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit
        task_id = str(user.get("session_key") or "")
        if ":" in task_id:
            task_id = task_id.split(":", 1)[1]
        log_audit(
            "git_proxy_access",
            user_id=user.get("id") or 0,
            operator_id=user.get("id") or 0,
            ip=request.client.host if request.client else "",
            detail={
                "repo_key": repo_key,
                "session_key": user.get("session_key") or "",
                "task_id": task_id,
                "auth_type": user.get("auth_type") or "",
                "session_kind": user.get("session_kind") or "",
                "agent_type": user.get("agent_type") or "",
                "method": request.method,
                "path": request.url.path,
                "status": int(status),
                "request_id": request.headers.get("x-request-id", ""),
            },
        )
    except Exception as e:
        log.warning(f"git_proxy audit failed repo={repo_key}: {e}")


async def _proxy(request: Request, owner: str, repo: str, suffix: str) -> Response:
    token = _basic_password(request)
    if not token:
        _record_vcs_auth_failure("other", 401)
        return JSONResponse(status_code=401, content={
            "code": 401, "error_code": "NOT_LOGGED_IN",
            "message": "Git proxy requires Basic Auth (username=tko, password=tko_)"},
            headers={"WWW-Authenticate": 'Basic realm="grape-git-proxy"'})
    _auth_channel = ("askpass_short" if token.startswith(GIT_CREDENTIAL_PREFIX)
                     else "cli_session")

    if token.startswith(GIT_CREDENTIAL_PREFIX):
        state = inspect_git_credential(token)
        if state.get("status") != "valid":
            raise _grant_error(state)
        info = state.get("info") or {}
        provider, _owner, _repo = _repo_from_path(owner, repo, {"repo_key": info.get("repo_key")})
        repo_key = to_repo_key(f"{provider}:{_owner}/{_repo}")
        state = verify_git_credential_for_repo(token, repo_key)
        if state.get("status") != "valid":
            raise _grant_error(state)
        user = _grant_user(state.get("info") or info)
    else:
        user = _user_from_token(token)
        provider, _owner, _repo = _repo_from_path(owner, repo, user)
        repo_key = to_repo_key(f"{provider}:{_owner}/{_repo}")

    if suffix == "git-receive-pack":
        from src.api.session_repo_scope import CAP_REPO_PUSH, check_session_capability
        try:
            check_session_capability(user, repo_key, CAP_REPO_PUSH)
        except HTTPException as _scope_exc:
            if _scope_exc.status_code == 403:
                _record_vcs_auth_failure(_auth_channel, 403)
            raise

    if user.get("session_kind") == "takeover" and suffix == "git-receive-pack":
        try:
            from src.domains.runtime import public as _rt_public
            _task_id = str(user.get("session_key") or "").split(":", 1)[-1]
            if _rt_public.takeover_finish_requested_any(_task_id):
                _record_vcs_auth_failure("cli_session", 403)
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "takeover_finish_pending_read_only",
                    "message": "接管已申请 finish，等待用户确认；确认前不能 push"})
        except HTTPException:
            raise
        except Exception as e:
            log.warning("git_proxy finish check failed: %s", e)

    try:
        upstream_token = str(_repo_token(_owner, _repo, user, provider))
    except HTTPException as _rt_exc:
        if _rt_exc.status_code in (401, 403):
            _record_vcs_auth_failure(_auth_channel, _rt_exc.status_code)
        raise
    base = clone_url(repo_key)
    url = f"{base}/{suffix}"
    if request.url.query:
        url += "?" + request.url.query

    headers = _upstream_headers(request, repo_key, upstream_token)
    timeout = httpx.Timeout(_MAX_TIMEOUT, connect=15.0, read=_MAX_TIMEOUT)
    client = httpx.AsyncClient(transport=_UPSTREAM_TRANSPORT, timeout=timeout)
    try:
        upstream_req = client.build_request(
            request.method, url, headers=headers, content=request.stream())
        resp = await client.send(upstream_req, stream=True)
    except Exception as e:
        await client.aclose()
        log.warning(f"git_proxy upstream failed repo={repo_key} method={request.method} url={url}: {e}")
        _audit_access(user, repo_key, request, 502)
        return JSONResponse(status_code=502, content={
            "code": 502, "error_code": "GIT_PROXY_UPSTREAM_FAILED",
            "message": f"Git 代理上游失败（{type(e).__name__}）"})

    log.info("git_proxy access method=%s repo=%s status=%s service=%s",
             request.method, repo_key, resp.status_code, request.query_params.get("service", ""))
    _audit_access(user, repo_key, request, resp.status_code)

    if resp.status_code >= 400:
        if resp.status_code in (401, 403):
            _record_vcs_auth_failure(_auth_channel, resp.status_code)
        try:
            _err_body = await resp.aread()
        except Exception as e:
            await resp.aclose()
            await client.aclose()
            log.warning(f"git_proxy error body read failed repo={repo_key}: {e}")
            return JSONResponse(status_code=502, content={
                "code": 502, "error_code": "GIT_PROXY_UPSTREAM_FAILED",
                "message": f"Git 代理读取上游错误响应失败（{type(e).__name__}）"})
        _err_text = _err_body.decode("utf-8", errors="replace")
        _reason = _archive_reason(resp.status_code, _err_text)
        _resp_headers = _response_headers(resp)
        await resp.aclose()
        await client.aclose()
        if _reason:
            payload = build_error_payload(
                status_code=resp.status_code, text=_err_text, headers=_resp_headers,
                repo=f"{_owner}/{_repo}", provider=provider,
                layer=FAILURE_LAYER_GIT_PROXY, reason=_reason)
            try:
                from src.domains.runtime.engine.repo_archive_watch import observe_repo_archived
                await asyncio.to_thread(
                    observe_repo_archived, repo_key, source="git_proxy",
                    payload=payload, evidence=f"{request.method} {suffix}")
            except Exception as e:
                log.warning(f"repo_archive observe failed source=git_proxy repo={repo_key}: {e}")
            _headers = {"x-grape-error-code": "repo_archived"}
            if payload.get("request_id"):
                _headers["x-request-id"] = str(payload["request_id"])
            return JSONResponse(status_code=resp.status_code, content=payload,
                                headers=_headers)
        if resp.status_code in (401, 403):
            _resp_headers = dict(_resp_headers)
            _resp_headers["x-grape-failure-layer"] = classify_failure_layer(
                resp.status_code, _err_text)
        return Response(content=_err_body, status_code=resp.status_code,
                        headers=_resp_headers)

    async def _body() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(_body(), status_code=resp.status_code,
                             headers=_response_headers(resp))


@router.get("/{owner}/{repo}/info/refs", operation_id="git_proxy_info_refs")
async def info_refs(owner: str, repo: str, request: Request):
    service = str(request.query_params.get("service") or "")
    if not _SERVICE_RE.match(service):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "GIT_PROXY_BAD_SERVICE",
            "message": "service 必须为 git-upload-pack 或 git-receive-pack"})
    return await _proxy(request, owner, repo, "info/refs")


@router.post("/{owner}/{repo}/git-upload-pack", operation_id="git_proxy_upload_pack")
@audited
async def upload_pack(owner: str, repo: str, request: Request):
    return await _proxy(request, owner, repo, "git-upload-pack")


@router.post("/{owner}/{repo}/git-receive-pack", operation_id="git_proxy_receive_pack")
@audited
async def receive_pack(owner: str, repo: str, request: Request):
    return await _proxy(request, owner, repo, "git-receive-pack")



add_subgroup_routes(router)
