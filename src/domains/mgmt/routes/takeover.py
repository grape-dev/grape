"""接管（takeover）HTTP 接口。

设计说明：接口约定见仓库内 takeover 文档。
5 个端点：
  POST /api/takeover/sessions                 开始（原子：cancel + mark + 签发 tko_ + bundle）
  GET  /api/takeover/sessions/{id}            状态 / 续期（?renew=1）
  POST /api/takeover/sessions/{id}/progress   进展写回 task_messages（actor=username）
  POST /api/takeover/sessions/{id}/finish     结束本节点（事件终态 + stage 推进 + 可选派发）
  POST /api/takeover/sessions/{id}/abort      放弃（只停，不重派）

鉴权：全部 user_only（`require_no_session_token` → user_scope 能力位）。
start 额外做 `check_repo_access`（接管 token 本身不走 admin 豁免）。
"""

from __future__ import annotations
from src.kernel.audit.decorators import audited

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.api.deps import require_no_session_token, require_user_or_takeover, check_repo_access, check_repo_write_access
from src.kernel.auth_sdk.auth_token import is_takeover_session
from src.kernel.config import log
# 接管服务走 owner 域 public 门面（原 import runtime.engine.takeover 内部模块）
from src.domains.runtime import public as svc

router = APIRouter(prefix="/api/takeover", tags=["takeover"])


def _not_owner(session_id: str, message: str) -> "svc.TakeoverError":
    """403 not_owner 统一形状（两条分支共用，避免 detail 拼装漂移）。

    两类调用方各有一条 403：`tko_` 被拿去读别人的会话、会话不属于当前用户。
    客户端据 `required_auth` 决定该换哪种凭据，`session_id` 回显便于排障——两者
    必须逐字一致，否则同一语义的错误在两条路径上表现不同。
    """
    return svc.TakeoverError(403, "not_owner", message,
                             {"required_auth": "user", "session_id": session_id})


# ----------------------------------------------------------------------------- bodies

class StartBody(BaseModel):
    repo_key: str = ""          # gitcode:owner/repo
    owner: str = ""
    repo: str = ""
    issue_number: str = ""
    agent_type: str = ""
    platform: str = ""          # dsh / claude-code / codex / ...
    host: str = ""
    client_version: str = ""
    supports: dict = Field(default_factory=dict)
    # 跨平台适配：宿主 OS / 架构 / shell（缺省 linux+bash，旧客户端不受影响）
    host_os: str = ""
    host_arch: str = ""
    host_shell: str = ""


class ProgressBody(BaseModel):
    messages: list = Field(default_factory=list)
    summary: str = ""
    # Issue #4361：运行代际（start/get 回执里的 session.generation）；未携带时不围栏。
    generation: int | None = None


class RequestFinishBody(BaseModel):
    summary: str = ""
    evidence: str = ""
    files_written: list = Field(default_factory=list)
    # 结构化结论（与 worker self-complete 同构）：动作清单 / 产出清单 / 下一步
    actions: list = Field(default_factory=list)
    artifacts: list = Field(default_factory=list)
    next_step: str = ""
    issue_summary: str = ""
    # Issue #4361：旧代提交完成内容同样被 409 stale_run 拒收。
    generation: int | None = None


class AttachBody(BaseModel):
    client_session: str = ""
    host: str = ""
    client_version: str = ""


class FinishBody(BaseModel):
    outcome: str = "completed"          # completed | failed
    summary: str = ""
    evidence: str = ""
    files_written: list = Field(default_factory=list)
    handoff: str = "a2a"                # a2a(默认) | none
    next_agent: str = ""
    actions: list = Field(default_factory=list)
    artifacts: list = Field(default_factory=list)
    issue_summary: str = ""
    # Issue #4361：运行代际；旧代 finish → 409 stale_run（不覆盖事件）；未携带不围栏。
    generation: int | None = None


class AbortBody(BaseModel):
    redispatch: bool = True
    reason: str = ""


# ----------------------------------------------------------------------------- helpers

def _repo_key(body: StartBody) -> str:
    rk = (body.repo_key or "").strip()
    if rk:
        return rk if ":" in rk else f"gitcode:{rk}"
    if body.owner and body.repo:
        return f"gitcode:{body.owner}/{body.repo}"
    return ""


def _auth_headers(request: Request) -> dict:
    """把调用方自己的凭据透传给内部 A2A 派发（保持同一用户身份）。"""
    headers: dict[str, str] = {}
    if request.headers.get("authorization"):
        headers["authorization"] = request.headers["authorization"]
    if request.headers.get("private-token"):
        headers["private-token"] = request.headers["private-token"]
    return headers


def _err(e: svc.TakeoverError) -> JSONResponse:
    """统一失败体：{ok:false, code, message, request_id}。

    request_id 取当前请求的 ContextVar（中间件注入），与日志里的 request_id 同值，
    用户/插件把这段回执贴回来即可直接定位日志行；未预期异常由服务层兜成
    `500 internal_error` 并写 log.exception（含堆栈）。
    """
    body = {"ok": False, "code": e.code, "message": e.message}
    try:
        from src.kernel.config import request_id_var
        body["request_id"] = request_id_var.get() or "-"
    except Exception:  # noqa: BLE001 - request_id 只是诊断字段，取不到不影响错误面
        body["request_id"] = "-"
    body.update(e.extra)
    return JSONResponse(status_code=e.status, content=body)


def _require_user_git_token(user: dict, repo_key: str) -> None:
    """接管前置门禁：tko_ 的 Git 传输只能用用户本人 token。

    S-3 口径：没有用户 token 时，接管会话即使签发成功也会在第一次 Git 操作
    失败（424）。这里把失败提前到 start，避免“接管成功、干活时才报错”。

    兼容：测试/历史 API Key 可能不带 `grape_` 前缀；真实 API Key 一定带。
    """
    from src.api.deps import get_user_token_for_repo
    tok = get_user_token_for_repo(repo_key, str(user.get("username") or ""),
                                  str(user.get("id") or ""))
    if tok:
        return
    _auth = str(user.get("auth_type") or "")
    _raw = str(user.get("token") or "")
    if _auth == "api_key" and not _raw.startswith("grape_"):
        # 非真实 API Key（测试夹具/历史内部 token）：不把测试环境卡死；
        # 真实 API Key 的 token 一定以 grape_ 开头，走下面的 424。
        return
    raise svc.TakeoverError(
        424, "TAKEOVER_USER_TOKEN_REQUIRED",
        "接管需要用户本人配置 GitCode token；请先在设置中配置后再发起接管",
        {"repo_key": repo_key, "settings_endpoint": "/api/settings/credentials"})


# ----------------------------------------------------------------------------- endpoints

@router.post("/sessions", operation_id="takeover_start",
             summary="Start takeover (atomic hand-off of a running task)")
@audited
def start_takeover(body: StartBody, request: Request,
                   user: dict = Depends(require_no_session_token)):
    """开始接管：找任务 → 取消 → 标记 takeover → 签发 tko_ → 返回 bundle。"""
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
        # warnings 是稳定 code 列表（端侧按 code 映射文案）；
        # 结构化字段（如 node_already_advanced 的 seq/agent_type）走 warning_details。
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
    """面板"接管中"状态的服务端来源：浏览器刷新/换标签后仍能拿到 active 会话。"""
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
            # tko_ 只可读取自己那条会话：客户端换 git 券前需要确认 session/repo 绑定，
            # 这条只读查询必须放行；写路径仍由 progress/request-finish 的归属校验兜住。
            from src.kernel.auth_sdk.auth_token import takeover_session_key as _tko_key
            if str(user.get("session_key") or "") != _tko_key(sess.get("task_id") or ""):
                raise _not_owner(session_id, "该接管 token 不属于此会话")
        elif not svc.same_user(sess.get("user_id"), user):
            raise _not_owner(session_id, "该接管会话不属于当前用户")
        # Issue #4361：status 查询即心跳——active 会话刷新租约（失败不阻断查询）。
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
            # 约束：续期只能由用户凭据授权。`tko_` 带 renew=1 时不再静默
            # 忽略——显式回 `renew_supported=false`，客户端据此不会把 200 误判成续期成功；
            # 用户凭据路径行为不变（`renew` 子对象 + renew_supported=true）。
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
        # 两类调用方：
        #  ① 用户（面板/grape_ key）：必须是会话所属用户；
        #  ② 本地会话自己（tko_ token）：只允许上报"自己这条接管"的进展
        #     —— 否则 agent 无法把进展写回平台（它没有 user_scope，这是设计使然）。
        if is_takeover_session(user):
            from src.kernel.auth_sdk.auth_token import takeover_session_key as _tko_key
            if str(user.get("session_key") or "") != _tko_key(sess.get("task_id") or ""):
                raise svc.TakeoverError(403, "not_owner", "该接管 token 不属于此会话")
        elif not svc.same_user(sess.get("user_id"), user):
            raise svc.TakeoverError(403, "not_owner", "该接管会话不属于当前用户")
        # Issue #4361：代际围栏在状态判定之前——被回收/取代的旧代上报返回 stale_run。
        svc.assert_run_generation(sess, body.generation)
        if sess.get("status") != svc.takeover_active_status():
            raise svc.TakeoverError(409, "not_active", f"接管会话已结束（{sess.get('status')}）")
        # Issue #4361/P1：request-finish 之后进入确认等待，禁止继续上报进展；
        # 否则 agent 可以在等用户确认期间继续改工作区/写结论，确认页面看到的内容会漂移。
        if int(sess.get("finish_requested_at") or 0) > 0:
            raise svc.TakeoverError(409, "finish_pending",
                                    "已完成申请，等待用户确认；确认前不能再写进展")
        res = svc.append_takeover_messages(task_id=sess.get("task_id") or "",
                                           entries=body.messages,
                                           actor=user.get("username") or str(user.get("id") or "user"))
        # 心跳：面板用它显示"本地最后活动 X 分钟前"（接管期间平台侧唯一的活性信号）
        # 表归运行域：走 owner public 的具名写原语（单库拓扑回落进程主库并提交），
        # 失败不阻断进展上报（与原实现同一姿态）。
        try:
            from src.domains.runtime import public as _rt_takeover  # noqa: PLC0415
            _rt_takeover.takeover_touch_updated_at_any(session_id, svc.now_iso())
        except Exception as _e:
            log.warning(f"takeover progress: touch updated_at failed: {_e}")
        # Issue #4361：progress 是租约心跳路径之一（失败不阻断进展上报）。
        _lease = svc.renew_takeover_lease(sess) or {}
        if body.summary:
            log.info(f"takeover {session_id} progress: {body.summary[:160]}")
        # 自动续期：progress 是 agent 的既有心跳路径；剩余 <15min 时静默把 token
        # 延时到 now+1h（4h 硬上限），不换 token 字符串，也不需要客户端再取一次。
        _renew = {}
        try:
            _renew = svc.renew_takeover_session(session_id=session_id, user=user) or {}
        except Exception as _e:  # noqa: BLE001 - 续期失败不阻断进展上报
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
    """agent（tko_）提交完成内容；推进仍由用户点 finish（user_scope）授权。"""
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
        # 返回契约（Issue #3910）：res 内的 ok/partial/warnings 覆盖默认 ok=True。
        # 真实派发失败 → ok=False + partial=True + warnings（事件终态仍按 outcome 落地）；
        # 外部调用方（如 dsh-web）应据 partial/warnings 告警，不应因 ok=False 重复 finish
        # （重复 finish 是幂等补偿路径，仅在 handoff_seq 为空时补派发）。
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
