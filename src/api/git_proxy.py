"""Git smart-HTTP 代理（P0-1）。

客户端只持有 tko_/tk_，通过 Basic Auth 访问本代理；代理在服务端换仓库 bot PAT，
再流式转发到 GitCode。客户端永远不接触 bot PAT。

端点：
  GET  /api/git-proxy/{owner}/{repo}.git/info/refs?service=git-upload-pack|git-receive-pack
  POST /api/git-proxy/{owner}/{repo}.git/git-upload-pack
  POST /api/git-proxy/{owner}/{repo}.git/git-receive-pack

边界：
  - 只支持标准 Git smart HTTP（HTTPS）；不支持 SSH / LFS（后续单独加）。
  - 复用 `_repo_token` 的同仓 + active 校验；不重新实现一套凭据判定。
  - Issue #4430：额外接受 `gcred_` 一次性券（`get_repo_git_credential?one_shot=true`
    签发），在调用上游前硬校验 TTL 与仓库绑定；通过后以 grant 身份现解析上游 token。
  - 代理进程无状态；会话状态每次查 DB，便于多副本。
"""
from __future__ import annotations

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
    GIT_CREDENTIAL_SESSION_PREFIX,
    SESSION_TOKEN_PREFIX,
    TAKEOVER_TOKEN_PREFIX,
    verify_session_token,
    verify_takeover_token,
)
from src.kernel.config import log
from src.kernel.credential_errors import classify_failure_layer
from src.kernel.repo_key import parse_repo_key, to_repo_key
from src.kernel.repo_archive import (
    FAILURE_LAYER_GIT_PROXY,
    build_error_payload,
    classify as _archive_reason,
)

router = APIRouter(prefix="/api/git-proxy", tags=["git-proxy"])

#: 测试可替换为 httpx.MockTransport；生产为 None（默认网络栈）。
_UPSTREAM_TRANSPORT: httpx.AsyncBaseTransport | None = None

_SERVICE_RE = re.compile(r"^git-(upload|receive)-pack$")
_MAX_TIMEOUT = 600.0


def _basic_password(request: Request) -> str:
    """从 Git Basic Auth 取 password（token）；用户名不参与鉴权。"""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        return ""
    try:
        raw = base64.b64decode(auth.split(" ", 1)[1].strip(), validate=True).decode("utf-8")
    except Exception:
        return ""
    _user, _sep, password = raw.partition(":")
    return password.strip()


def _record_vcs_auth_failure(channel: str, status_code) -> None:
    try:
        from src.kernel.vcs_token_metrics import record_auth_failure
        record_auth_failure(channel, status_code)
    except Exception:
        pass


def _user_from_token(token: str) -> dict:
    """tko_/tk_ → user dict（字段与 deps.get_current_user_or_api_key 对齐）。"""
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
    _record_vcs_auth_failure("cli_session", 401)
    raise HTTPException(status_code=401, detail={
        "code": 401, "error_code": "NOT_LOGGED_IN",
        "message": "Git proxy requires a tko_/tk_ session token in Basic Auth"})


def _grant_error(state: dict) -> HTTPException:
    """一次性券的鉴权层拒绝（Issue #4430）：TTL / 仓库绑定在代理处硬校验。"""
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
    """grant 行 → user dict（身份来自签发时落库的记录，不接受客户端自述）。

    代理随后用该身份现解析上游平台 token（`_repo_token`），所以平台 token 永不
    出现在客户端侧，也不需要在库里保存第二份明文。
    """
    # 签发时 session_key 形如 ``gitcredential:<原会话键>:<随机串>``（见 grant 模块），
    # 取回原会话键供 scene 关联仓作用域判定；原会话键本身可能含冒号（如 ``conv:<id>``、
    # ``takeover:<task_id>``），因此按最后一个冒号从右截，不能 split(":", 2)[1]。
    ns = str(info.get("session_key") or "")
    orig_key = ns
    if ns.startswith(GIT_CREDENTIAL_SESSION_PREFIX):
        orig_key = ns[len(GIT_CREDENTIAL_SESSION_PREFIX):].rsplit(":", 1)[0] or ns
    # A9：券只记录签发目标仓（可能是场景关联仓），关联仓判定必须以原会话仓为准。
    # 原会话行不在时退回券绑定仓（历史 standalone 券；签发路径总已先校验会话身份）。
    session_repo = session_repo_for_grant(orig_key)
    return {
        "id": info.get("user_id") or 0, "username": "", "token": "",
        "token_type": SESSION_TOKEN, "auth_type": SESSION_TOKEN,
        "session_kind": "worker", "session_key": orig_key,
        "repo_key": session_repo or str(info.get("repo_key") or ""),
        "agent_type": str(info.get("agent_type") or "worker"),
    }


def _repo_from_path(owner: str, repo: str, user: dict) -> tuple[str, str, str]:
    """路径 → (provider, owner, repo)；repo 允许带 .git 后缀。"""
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
    """保留 Git 协议头，剔除客户端凭据，注入服务端 bot PAT。"""
    headers: dict[str, str] = {}
    for k, v in request.headers.items():
        _k = k.lower()
        if _k in ("host", "authorization", "connection"):
            continue
        headers[k] = v
    # 不让上游按协商压缩，避免 aiter_raw 与 Content-Encoding 语义打架。
    headers["accept-encoding"] = "identity"
    if token:
        headers["authorization"] = clone_auth_header(repo_key, token)
    # 空 token 表示匿名读公开仓：不要发 Basic x-access-token:（GitCode 会 401）。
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
    """Git 代理访问审计：只落身份/目标/结果，不落 token/PAT。"""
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
    except Exception as e:  # noqa: BLE001 - 审计失败不得阻断 Git 传输
        log.warning(f"git_proxy audit failed repo={repo_key}: {e}")


async def _proxy(request: Request, owner: str, repo: str, suffix: str) -> Response:
    token = _basic_password(request)
    if not token:
        _record_vcs_auth_failure("cli_session", 401)
        return JSONResponse(status_code=401, content={
            "code": 401, "error_code": "NOT_LOGGED_IN",
            "message": "Git proxy requires Basic Auth (username=tko, password=tko_)"},
            headers={"WWW-Authenticate": 'Basic realm="grape-git-proxy"'})
    _auth_channel = ("askpass_short" if token.startswith(GIT_CREDENTIAL_PREFIX)
                     else "cli_session")

    # Issue #4430：一次性代理券（gcred_）走同一代理，但身份与 TTL 以签发时落库的
    # grant 行为准：先用 grant 的仓库键解析 provider/owner/repo，再校验仓库绑定；
    # 过期券在到达上游前就被拒绝，不会产生远端写入。
    if token.startswith(GIT_CREDENTIAL_PREFIX):
        # 先只读取出 grant 的仓库键，用于把请求路径解析成 (provider, owner, repo)；
        # 仓库绑定判据只走 verify_git_credential_for_repo 单点实现（与单测同源），
        # 代理这里不再内联第二套 same_repo_key 判据，避免安全关键判据漂移。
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

    # A9：git 传输层与 git-repo 端点同口径。关联仓只授权「建单 + 评论 + 读」，
    # 所以 receive-pack（代码写通道）在关联仓必须拒绝——否则 tk_ 能绕过能力闸直接 push。
    # 会话仓不受影响（check_session_capability 只对关联仓判能力）；off 档整段跳过。
    if suffix == "git-receive-pack":
        from src.api.session_repo_scope import CAP_REPO_PUSH, check_session_capability
        try:
            check_session_capability(user, repo_key, CAP_REPO_PUSH)
        except HTTPException as _scope_exc:
            if _scope_exc.status_code == 403:
                _record_vcs_auth_failure("cli_session", 403)
            raise

    # S-4：finish 申请后只能读；push 必须等用户确认完成。
    # 只冻结 push；info/refs 与 upload-pack（clone/fetch）仍可读。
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
        except Exception as e:  # noqa: BLE001 - 判定失败不阻断读路径
            log.warning("git_proxy finish check failed: %s", e)

    # 复用现有同仓 + active 校验；返回的 token 只用于服务端出站。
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
    except Exception as e:  # noqa: BLE001 - 上游/网络错误必须可归因
        await client.aclose()
        log.warning(f"git_proxy upstream failed repo={repo_key} method={request.method} url={url}: {e}")
        _audit_access(user, repo_key, request, 502)
        return JSONResponse(status_code=502, content={
            "code": 502, "error_code": "GIT_PROXY_UPSTREAM_FAILED",
            "message": f"Git 代理上游失败（{type(e).__name__}）"})

    log.info("git_proxy access method=%s repo=%s status=%s service=%s",
             request.method, repo_key, resp.status_code, request.query_params.get("service", ""))
    _audit_access(user, repo_key, request, resp.status_code)

    # Issue #6045：archived 特征响应（push 403 CH.00905403 / 404 Project not found）
    # 归一为结构化错误码 repo_archived，携带 request-id + 恢复指引 + 失败层。
    # 仅对 >=400 的失败响应做判别（正常 push/pull 流式转发零额外开销）。
    if resp.status_code >= 400:
        if resp.status_code in (401, 403):
            _record_vcs_auth_failure(_auth_channel, resp.status_code)
        try:
            _err_body = await resp.aread()
        except Exception as e:  # noqa: BLE001 - 读取失败回退原流式语义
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
                # 观测含 DB/审计 I/O：卸载到线程池，避免阻塞 async 事件循环。
                await asyncio.to_thread(
                    observe_repo_archived, repo_key, source="git_proxy",
                    payload=payload, evidence=f"{request.method} {suffix}")
            except Exception as e:  # noqa: BLE001 - 观测失败不改变代理错误语义
                log.warning(f"repo_archive observe failed source=git_proxy repo={repo_key}: {e}")
            _headers = {"x-grape-error-code": "repo_archived"}
            if payload.get("request_id"):
                _headers["x-request-id"] = str(payload["request_id"])
            return JSONResponse(status_code=resp.status_code, content=payload,
                                headers=_headers)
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
async def upload_pack(owner: str, repo: str, request: Request):
    return await _proxy(request, owner, repo, "git-upload-pack")


@router.post("/{owner}/{repo}/git-receive-pack", operation_id="git_proxy_receive_pack")
async def receive_pack(owner: str, repo: str, request: Request):
    return await _proxy(request, owner, repo, "git-receive-pack")