from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.api.auth_caps import (
    bound_repo_key,
    is_repo_session,
    session_can_write_repo,
)
from src.api.deps import get_current_user_or_api_key
from src.domains.runtime.pr_review_anchor import (
    ERROR_INVALID,
    ERROR_NOT_FOUND,
    ERROR_READ,
    ERROR_WRITE,
    SOURCE_PLATFORM,
    AnchorInvalid,
    AnchorReadError,
    AnchorWriteError,
    normalize_pr,
    read_anchor,
    upsert_anchor,
)
from src.domains.runtime.routes.repo_access import require_repo_access
from src.domains.runtime.task_access import is_platform_admin
from src.kernel.config import log
from src.kernel.repo_key import canonicalize_repo_key, to_repo_key

router = APIRouter()

_SESSION_ANCHOR_WRITERS = ("qa", "sre")


class ReviewAnchorBody(BaseModel):
    repo_key: str = ""
    pr_number: int = Field(default=0, description="PR 号（正整数，缺省 0 非法）")
    reviewed_head_sha: str = Field(default="", description="最近被审 head（40 位 sha）")
    anchor_source: str = Field(default="", description="锚点来源（缺省 platform_anchor）")
    updated_by: str = Field(default="", description="写入方；缺省取当前身份")


def _resolve_repo_key(user: dict, requested: str) -> str:
    repo_key = (requested or "").strip()
    if is_repo_session(user):
        scope = bound_repo_key(user)
        if not scope:
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "会话 token 未绑定仓库作用域"})
        if repo_key and not session_can_write_repo(user, repo_key):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "无权访问该仓库锚点（作用域不匹配）"})
        return canonicalize_repo_key(to_repo_key(scope))
    if not repo_key:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": ERROR_INVALID, "message": "repo_key 必填"})
    return canonicalize_repo_key(to_repo_key(repo_key))


def _read_error_503(e: AnchorReadError) -> HTTPException:
    return HTTPException(status_code=503, detail={
        "code": 503, "error_code": ERROR_READ,
        "message": "审查锚点读取失败（DB/连接故障），请重试",
        "detail": str(e)[:300],
    })


def _write_error_503(e: AnchorWriteError) -> HTTPException:
    return HTTPException(status_code=503, detail={
        "code": 503, "error_code": ERROR_WRITE,
        "message": "审查锚点写入失败（DB/连接故障），请重试",
        "detail": str(e)[:300],
    })


def _anchor_write_source(user: dict, requested: str) -> str:
    if is_platform_admin(user):
        return (requested or "").strip() or SOURCE_PLATFORM
    return SOURCE_PLATFORM


def _identity(user: dict) -> str:
    ident = str(user.get("username") or user.get("name")
                or user.get("id") or "").strip()
    if ident and ident != "0":
        return ident
    agent = str(user.get("agent_type") or "").strip().lower()
    session_key = str(user.get("session_key") or "").strip()
    if agent or session_key:
        return f"session:{agent}:{session_key}"
    return ""


@router.get(
    "/pr-review-anchor",
    operation_id="runtime_pr_review_anchor_get",
    summary="Read per-PR review anchor",
    description=(
        "按 (repo_key, pr_number) 返回最近一次被审 head 的持久化锚点："
        "reviewed_head_sha / anchor_source / updated_by / updated_at。"
        "锚点缺失返回 404 + error_code=PR_REVIEW_ANCHOR_NOT_FOUND（不静默返回空）。"))
def get_pr_review_anchor(
        repo_key: str = Query("", description="仓库 key；会话 token 可省略"),
        pr_number: int = Query(0, description="PR 号"),
        user: dict = Depends(get_current_user_or_api_key)):
    _rk = _resolve_repo_key(user, repo_key)
    if not is_repo_session(user):
        require_repo_access(user, _rk)
    try:
        anchor = read_anchor(_rk, pr_number)
    except AnchorReadError as e:
        raise _read_error_503(e)
    if not anchor:
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "error_code": ERROR_NOT_FOUND,
            "message": f"未找到 (repo={_rk}, pr=#{normalize_pr(pr_number)}) 的审查锚点",
        })
    return {"ok": True, "anchor": anchor}


@router.put(
    "/pr-review-anchor",
    operation_id="runtime_pr_review_anchor_put",
    summary="Upsert per-PR review anchor",
    description=(
        "写入 (repo_key, pr_number) 最近被审 head（40 位 sha）与来源。"
        "唯一键 (repo_key, pr_number) 保证每 PR 一行，重复写幂等。"
        "会话 token（tk_/tko_）仅 agent_type ∈ {qa, sre} 可写，其余返回 403；"
        "用户级身份需对仓库有访问权限，否则返回 403。"))
@audited
def put_pr_review_anchor(
        body: ReviewAnchorBody,
        user: dict = Depends(get_current_user_or_api_key)):
    _rk = _resolve_repo_key(user, body.repo_key)
    if not is_repo_session(user):
        require_repo_access(user, _rk)
    if is_repo_session(user):
        _agent = str(user.get("agent_type") or "").strip().lower()
        if _agent not in _SESSION_ANCHOR_WRITERS:
            raise HTTPException(status_code=403, detail={
                "code": 403,
                "message": f"agent_type={_agent} 不能写审查锚点（仅 qa/sre）"})
    _actor = _identity(user)
    if is_platform_admin(user):
        updated_by = (body.updated_by or "").strip() or _actor
    else:
        updated_by = _actor
    source = _anchor_write_source(user, body.anchor_source)
    try:
        anchor = upsert_anchor(
            _rk, body.pr_number, body.reviewed_head_sha,
            anchor_source=source, updated_by=updated_by)
    except AnchorInvalid as e:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": ERROR_INVALID, "message": str(e)})
    except AnchorWriteError as e:
        raise _write_error_503(e)
    except AnchorReadError as e:
        raise _read_error_503(e)
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("pr_review_anchor_set",
                  user_id=user.get("id", 0) or 0,
                  operator_id=user.get("id", 0) or 0,
                  detail={
                      "repo_key": _rk, "pr_number": int(anchor.get("pr_number") or 0),
                      "reviewed_head_sha": str(anchor.get("reviewed_head_sha") or "")[:40],
                      "anchor_source": str(anchor.get("anchor_source") or ""),
                      "updated_by": updated_by})
    except Exception as _au:
        log.warning(f"pr review anchor audit failed (repo={_rk}): {_au}")
    return {"ok": True, "anchor": anchor}
