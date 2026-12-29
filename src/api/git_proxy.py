from __future__ import annotations
from src.kernel.audit.decorators import audited

import asyncio
import base64
import os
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
from src.kernel.db_errors import DB_ERRORS
_TOKEN_PROBE_EXPECTED_ERRORS = (
    ImportError, AttributeError, RuntimeError) + DB_ERRORS
from src.kernel.repo_archive import (
    FAILURE_LAYER_GIT_PROXY,
    build_error_payload,
    classify as _archive_reason,
)
from src.kernel.upstream_repo import (
    FAILURE_LAYER_GIT_PROXY as UPSTREAM_FAILURE_LAYER_GIT_PROXY,
    UPSTREAM_REPO_UNAVAILABLE,
    build_error_payload as build_upstream_error_payload,
    classify as _upstream_reason,
)
from src.domains.runtime.vcs.upstream_repo_runtime import (
    observe_upstream_repo_unavailable,
)
from src.kernel.repo_key import parse_repo_key, to_repo_key
from src.kernel.vcs_token_metrics import record_auth_failure_safe as _record_vcs_auth_failure
from src.kernel.subgroup_routing import add_subgroup_routes

router = APIRouter(prefix="/api/git-proxy", tags=["git-proxy"])

_UPSTREAM_TRANSPORT: httpx.AsyncBaseTransport | None = None

_SERVICE_RE = re.compile(r"^git-(upload|receive)-pack$")
_MAX_TIMEOUT = 600.0
_RECEIVE_PACK_HEAD_LIMIT = int(os.environ.get(
    "GRAPE_RECEIVE_PACK_HEAD_LIMIT", "65536"))


def _session_task_id(user: dict) -> str:
    key = str(user.get("session_key") or "")
    if ":" in key:
        return key.split(":", 1)[1]
    return key


def _find_flush_pkt(buf: bytes, start: int = 0) -> int:
    pos = start
    while pos + 4 <= len(buf):
        hex_len = buf[pos:pos + 4]
        try:
            pkt_len = int(hex_len, 16)
        except ValueError:
            return -1
        if pkt_len == 0:
            return pos
        if pkt_len < 4:
            return -1
        pos += pkt_len
    return -1


async def _buffer_receive_pack_head(stream) -> tuple[bytes, object]:
    prefix = bytearray()
    iterator = stream.__aiter__()
    while True:
        try:
            chunk = await iterator.__anext__()
        except StopAsyncIteration:
            break
        prefix += chunk
        if _find_flush_pkt(bytes(prefix)) >= 0 or len(prefix) >= _RECEIVE_PACK_HEAD_LIMIT:
            break

    async def _rest():
        async for chunk in iterator:
            yield chunk

    return bytes(prefix), _rest()


async def _body_with_prefix(prefix: bytes, rest) -> AsyncIterator[bytes]:
    if prefix:
        yield prefix
    async for chunk in rest:
        yield chunk


def _receive_pack_pr_query_token(repo_key: str) -> str:
    try:
        from src.domains.mgmt.public import workflow_probe_token
        tok = str(workflow_probe_token(repo_key) or "")
        if tok:
            return tok
    except _TOKEN_PROBE_EXPECTED_ERRORS as e:
        log.debug(f"git_proxy workflow_probe_token fallback failed repo={repo_key}: {e}")
    except Exception as e:
        log.warning(
            f"git_proxy workflow_probe_token unexpected failure "
            f"repo={repo_key} type={e.__class__.__name__}: {e}")
    try:
        from src.domains.mgmt.user.db import get_gitcode_token
        return str(get_gitcode_token(repo_key) or "")
    except _TOKEN_PROBE_EXPECTED_ERRORS as e:
        log.debug(f"git_proxy get_gitcode_token fallback failed repo={repo_key}: {e}")
        return ""
    except Exception as e:
        log.warning(
            f"git_proxy get_gitcode_token unexpected failure "
            f"repo={repo_key} type={e.__class__.__name__}: {e}")
        return ""


async def _receive_pack_head_ref_check(user: dict, repo_key: str,
                                       ref_names: list[str],
                                       token: str = "") -> dict:
    from src.domains.runtime.engine.branch_guard import (
        MARKER_PR_HEAD_CLEANUP_KEY, apply_marker_pr_head_cleanup,
        check_receive_pack_refs, clear_pr_query_cache)
    task_id = _session_task_id(user)
    if not task_id:
        return {"blocked": False}
    try:
        from src.domains.runtime.engine.service import get_task
        task = await asyncio.to_thread(get_task, task_id)
    except Exception as e:
        log.warning(f"git_proxy receive-pack task lookup failed repo={repo_key}: {e}")
        return {"blocked": True, "reason": "task_lookup_failed",
                "message": "任务归因异常，已阻断本次推送（fail-closed）"}
    if not task:
        return {"blocked": False}
    _tk_repo = str(task.get("repo_key") or "")
    if _tk_repo and _tk_repo != repo_key:
        return {"blocked": False}
    cwd = str(task.get("cwd") or "")
    if not cwd:
        return {"blocked": False}
    _pr_token = str(token or "").strip() or _receive_pack_pr_query_token(repo_key)
    try:
        verdict = await asyncio.to_thread(
            check_receive_pack_refs, ref_names, cwd, repo_key,
            token=_pr_token)
    except Exception as e:
        clear_pr_query_cache()
        log.warning(f"git_proxy receive-pack head.ref check failed repo={repo_key}: {e}")
        return {"blocked": True, "reason": "consistency_check_failed",
                "message": "推送分支一致性校验异常，已阻断本次推送（fail-closed）"}
    try:
        if verdict.get(MARKER_PR_HEAD_CLEANUP_KEY):
            await asyncio.to_thread(
                apply_marker_pr_head_cleanup, verdict, cwd, repo_key)
        if verdict.get("checked") and not verdict.get("ok"):
            return {"blocked": True, "reason": verdict.get("reason"),
                    "message": verdict.get("message") or "branch head.ref mismatch"}
        return {"blocked": False}
    finally:
        clear_pr_query_cache()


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

    content = request.stream()
    if suffix == "git-receive-pack":
        from src.domains.runtime.engine.branch_guard import parse_receive_pack_refs
        _prefix, _rest = await _buffer_receive_pack_head(request.stream())
        _ref_names = parse_receive_pack_refs(_prefix)
        _verdict = await _receive_pack_head_ref_check(
            user, repo_key, _ref_names, token=upstream_token)
        if _verdict.get("blocked"):
            _audit_access(user, repo_key, request, 403)
            return JSONResponse(status_code=403, content={
                "code": 403, "error_code": "BRANCH_HEAD_REF_MISMATCH",
                "message": _verdict.get("message") or "推送分支与 PR 目标分支不一致，已阻断",
                "reason": _verdict.get("reason") or ""})
        content = _body_with_prefix(_prefix, _rest)

    headers = _upstream_headers(request, repo_key, upstream_token)
    timeout = httpx.Timeout(_MAX_TIMEOUT, connect=15.0, read=_MAX_TIMEOUT)
    client = httpx.AsyncClient(transport=_UPSTREAM_TRANSPORT, timeout=timeout)
    try:
        upstream_req = client.build_request(
            request.method, url, headers=headers, content=content)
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
        _up_reason = _upstream_reason(resp.status_code, _err_text)
        if _up_reason:
            _up_payload = build_upstream_error_payload(
                status_code=resp.status_code, text=_err_text, headers=_resp_headers,
                repo_key=repo_key, repo=f"{_owner}/{_repo}", provider=provider,
                layer=UPSTREAM_FAILURE_LAYER_GIT_PROXY, reason=_up_reason)
            try:
                await asyncio.to_thread(
                    observe_upstream_repo_unavailable, repo_key,
                    source="git_proxy", payload=_up_payload,
                    evidence=f"{request.method} {suffix}")
            except Exception as e:  # noqa: BLE001 - 观测失败不改变代理错误语义
                log.warning(f"upstream_repo observe failed source=git_proxy repo={repo_key}: {e}")
            _up_headers = {"x-grape-error-code": UPSTREAM_REPO_UNAVAILABLE}
            if _up_payload.get("request_id"):
                _up_headers["x-request-id"] = str(_up_payload["request_id"])
            return JSONResponse(status_code=resp.status_code, content=_up_payload,
                                headers=_up_headers)
        # 非归档失败：保留上游状态码/响应头，body 已读入内存（错误体量小）。
        # Issue #6006：401/403 不改 body（git smart-HTTP 客户端依赖上游原文），
        # 仅追加失败层响应头，让「本会话全端点 403」下一次可直接归因。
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
