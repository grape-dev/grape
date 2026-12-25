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
from src.kernel.repo_archive import (
    FAILURE_LAYER_GIT_PROXY,
    build_error_payload,
    classify as _archive_reason,
)
from src.kernel.repo_key import parse_repo_key, to_repo_key
from src.kernel.vcs_token_metrics import record_auth_failure_safe as _record_vcs_auth_failure
from src.kernel.subgroup_routing import add_subgroup_routes  # noqa: E402

router = APIRouter(prefix="/api/git-proxy", tags=["git-proxy"])

#: 测试可替换为 httpx.MockTransport；生产为 None（默认网络栈）。
_UPSTREAM_TRANSPORT: httpx.AsyncBaseTransport | None = None

_SERVICE_RE = re.compile(r"^git-(upload|receive)-pack$")
_MAX_TIMEOUT = 600.0
#: Issue #7475：receive-pack 命令段（首个 flush-pkt 之前）的缓冲上限；超过即停止
#: 增量读取并按已解析部分判定，剩余字节原样透传，避免把 packfile 读入内存。
#: B2 数值来源：git 协议 pkt-line 行上限 65520（RFC git-protocol §pkt-line），
#: 命令段含多条 pkt-line + flush，65536 = 65520 + 16 bytes headroom。
#: 部署侧可经环境变量调整以适配超大引用列表。
_RECEIVE_PACK_HEAD_LIMIT = int(os.environ.get(
    "GRAPE_RECEIVE_PACK_HEAD_LIMIT", "65536"))


def _session_task_id(user: dict) -> str:
    """会话身份 → 任务 id（worker 的 session_key 即 task_id；takeover 形如
    ``takeover:<task_id>``）。与 ``_audit_access`` 的 task_id 口径一致。"""
    key = str(user.get("session_key") or "")
    if ":" in key:
        return key.split(":", 1)[1]
    return key


def _find_flush_pkt(buf: bytes, start: int = 0) -> int:
    """在 pkt-line 缓冲中从 *start* 起按 pkt-line 长度边界查找 flush-pkt (``0000``)。

    返回 flush-pkt 起始偏移；未找到返回 -1。
    不得用 ``b"0000" in buf`` 子串匹配——全零旧 SHA（新分支推送）等数据段
    也含 ``"0000"``，子串命中会在命令段远未结束时提前终止。
    """
    pos = start
    while pos + 4 <= len(buf):
        hex_len = buf[pos:pos + 4]
        try:
            pkt_len = int(hex_len, 16)
        except ValueError:
            # 非 hex 对齐——数据可能不完整或格式异常，停止扫描
            return -1
        if pkt_len == 0:
            return pos  # flush-pkt
        if pkt_len < 4:
            return -1  # 非法 pkt-line 长度
        pos += pkt_len
    return -1  # 缓冲不完整，尚未读到 flush-pkt


async def _buffer_receive_pack_head(stream) -> tuple[bytes, object]:
    """读取 receive-pack 请求直到命令段结束（flush-pkt ``0000``）或达上限。

    返回 ``(prefix, rest_iterator)``：prefix 含已读取的全部字节（含命令段及可能
    已带入的后续字节），rest_iterator 续读剩余请求体，二者拼接即原始请求。
    """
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


async def _receive_pack_head_ref_check(user: dict, repo_key: str,
                                       ref_names: list[str]) -> dict:
    """receive-pack 前置闸：目标分支名必须等于任务工位的 PR head.ref。

    以任务 ``cwd`` 定位工作区标记（与 pre-push 钩子同源），非 PR 工位/无任务上下文
    不参与校验；标记存在但不可读时按 fail-closed 阻断。校验异常不得放行本通道。
    """
    from src.domains.runtime.engine.branch_guard import check_receive_pack_refs
    task_id = _session_task_id(user)
    if not task_id:
        return {"blocked": False}
    try:
        from src.domains.runtime.engine.service import get_task
        task = await asyncio.to_thread(get_task, task_id)
    except Exception as e:  # noqa: BLE001 - 无法归因任务时 fail-closed，不放行写通道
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
    try:
        verdict = await asyncio.to_thread(check_receive_pack_refs, ref_names, cwd)
    except Exception as e:  # noqa: BLE001 - 校验异常 fail-closed，不放行写通道
        log.warning(f"git_proxy receive-pack head.ref check failed repo={repo_key}: {e}")
        return {"blocked": True, "reason": "consistency_check_failed",
                "message": "推送分支一致性校验异常，已阻断本次推送（fail-closed）"}
    if verdict.get("checked") and not verdict.get("ok"):
        return {"blocked": True, "reason": verdict.get("reason"),
                "message": verdict.get("message") or "branch head.ref mismatch"}
    return {"blocked": False}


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
    _record_vcs_auth_failure("other", 401)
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
    # 原会话键由 ``inspect_git_credential`` 的 ``task_session_key`` 提供：它按最后一个
    # 冒号从右截还原，含冒号的 ``conv:<id>`` 不会被截断。
    # A9：券只记录签发目标仓（可能是场景关联仓），关联仓判定必须以原会话仓为准。
    # 原会话行不在时退回券绑定仓（历史 standalone 券；签发路径总已先校验会话身份）。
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
        _record_vcs_auth_failure("other", 401)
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
                _record_vcs_auth_failure(_auth_channel, 403)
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

    # Issue #7475：receive-pack 写通道前置闸——本地分支 ≠ 任务工位 PR head.ref 时阻断，
    # 避免把本地分支名直接推到远端新建 `{head.ref}-pr-{N}` 游离分支。
    content = request.stream()
    if suffix == "git-receive-pack":
        from src.domains.runtime.engine.branch_guard import parse_receive_pack_refs
        _prefix, _rest = await _buffer_receive_pack_head(request.stream())
        _ref_names = parse_receive_pack_refs(_prefix)
        _verdict = await _receive_pack_head_ref_check(user, repo_key, _ref_names)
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
@audited
async def upload_pack(owner: str, repo: str, request: Request):
    return await _proxy(request, owner, repo, "git-upload-pack")


@router.post("/{owner}/{repo}/git-receive-pack", operation_id="git_proxy_receive_pack")
@audited
async def receive_pack(owner: str, repo: str, request: Request):
    return await _proxy(request, owner, repo, "git-receive-pack")



add_subgroup_routes(router)
