import logging

from fastapi import HTTPException

from src.api.deps import get_user_token_for
from src.domains.mgmt.user.hosting_permission import (
    can_claim_orphan_hosting,
    can_repair_hosting,
)
from src.domains.mgmt.user.repo_ownership import _raise_claim_forbidden

log = logging.getLogger("src.domains.mgmt.routes.repos")


def _token_for_user_provider(user: dict, repo_key: str) -> str | None:
    """查询失败返回 None（区分于「未绑定」的空字符串），由调用方映射 503。"""
    from src.kernel.repo_key import parse_repo_key
    _prov = parse_repo_key(repo_key)[0]
    try:
        return get_user_token_for(
            str((user or {}).get("username") or ""),
            user_id=str((user or {}).get("id") or ""), provider=_prov) or ""
    except Exception as exc:
        log.warning(
            f"_token_for_user_provider: credential lookup failed "
            f"provider={_prov or '-'} user_id={str((user or {}).get('id') or '-')} "
            f"error={type(exc).__name__}: {exc}")
        return None


def _require_repair_hosting(user: dict, repo_key: str, action: str,
                            *, allow_claim: bool = False,
                            api_token: str | None = None) -> dict:
    from src.api.deps import check_repo_access, check_repo_write_access
    from src.domains.mgmt.user.db import managed_repo_exists
    _access_exc = None
    try:
        check_repo_access(user, repo_key)
        check_repo_write_access(user, repo_key, "repo.settings.write")
    except HTTPException as _exc:
        if managed_repo_exists(repo_key) and not allow_claim:
            raise
        _access_exc = _exc
    _tok = api_token
    if _tok is None:
        _tok = _token_for_user_provider(user, repo_key)
        if _tok is None:
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
                "message": "用户凭据查询暂不可用，请稍后重试", "retryable": True})
    decision = can_repair_hosting(user, repo_key, api_token=_tok)
    if not decision.get("allowed") and allow_claim \
            and decision.get("reason_code") == "REPO_UNOWNED_REQUIRES_CLAIM":
        claim = can_claim_orphan_hosting(user, repo_key, api_token=_tok)
        if claim.get("allowed"):
            return {**claim, "allowed_actions": ["claim", "rehost"],
                    "reason_code": "ORPHAN_UPSTREAM_ADMIN",
                    "host_user_id": str(decision.get("host_user_id") or "")}
    if _access_exc is not None:
        # 修复入口不承担认领：孤儿仓由上游管理员调用时优先回明确「需显式认领/rehost」，
        # 而不是泛化的未托管访问拒绝；其余场景仍按通用访问闸门拒绝。
        _unowned_repair = (not allow_claim
                           and str(decision.get("reason_code") or "")
                           == "REPO_UNOWNED_REQUIRES_CLAIM")
        if not _unowned_repair:
            raise _access_exc
    if decision.get("allowed"):
        return decision
    _reason = str(decision.get("reason_code") or "REPO_CLAIM_FORBIDDEN")
    if _reason == "CAPABILITY_REQUIRED":
        from src.api.auth_caps import USER_SCOPE, capability_required_detail
        raise HTTPException(status_code=403, detail=capability_required_detail(
            USER_SCOPE, user, "需要 user_scope 用户凭据"))
    if _reason == "TOKEN_NOT_BOUND":
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TOKEN_NOT_BOUND",
            "message": "缺少用户 API Token，请重新登录",
            "missing": ["token"], "step": "user_token"})
    if _reason in ("REPO_CLAIM_FORBIDDEN", "REPO_UNOWNED_REQUIRES_CLAIM"):
        if _reason == "REPO_UNOWNED_REQUIRES_CLAIM":
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "REPO_UNOWNED_REQUIRES_CLAIM",
                "message": "该仓库尚未登记托管人，一键修复不承担认领；请由上游仓库管理员走显式重新托管（rehost）入口认领",
                "repo_key": repo_key, "required_action": "claim"})
        _raise_claim_forbidden(user, repo_key)
    if _reason == "REPO_HOSTED_BY_OTHER":
        from src.domains.mgmt.user.db import (
            get_managed_repo_owner_row_strict, get_host_vcs_username,
        )
        _row = {}
        try:
            _row = get_managed_repo_owner_row_strict(repo_key) or {}
        except Exception as _owner_exc:
            log.warning(f"hosting repair: owner row lookup failed "
                        f"({repo_key}): {_owner_exc}")
        _repair_login = str(_row.get("host_login") or "").strip() or "另一位用户"
        if _repair_login == "另一位用户":
            try:
                _repair_login = get_host_vcs_username(repo_key) or "另一位用户"
            except Exception as _login_exc:
                log.warning(f"hosting repair: host login lookup failed "
                            f"({repo_key}): {_login_exc}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "REPO_HOSTED_BY_OTHER",
            "message": f"该仓库已由 {_repair_login} 托管，修复托管不会变更归属；"
                       "需原托管人本人，或具备组织 owner/admin 且上游仓库管理员权限的用户"
                       f"显式重新托管（{action}）",
            "host_user": _repair_login,
            "required_action": ""})
    if _reason == "UPSTREAM_RATE_LIMITED":
        raise HTTPException(status_code=429, detail={
            "code": 429, "error_code": _reason,
            "message": "上游平台限流，请稍后重试", "retryable": True})
    if decision.get("retryable"):
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": _reason,
            "message": _repair_denied_message(_reason), "retryable": True})
    raise HTTPException(status_code=403, detail={
        "code": 403, "error_code": _reason,
        "message": _repair_denied_message(_reason),
        "required_action": str(decision.get("required_action") or "")})


def _repair_denied_message(reason: str) -> str:
    if reason == "REPO_ADMIN_REQUIRED":
        return "平台账号不是该仓库管理员，需仓库管理员（admin/owner）权限"
    if reason == "UPSTREAM_CREDENTIAL_INVALID":
        return "绑定的平台凭据已失效或被上游拒绝，请重新绑定后再试"
    if reason == "UPSTREAM_RATE_LIMITED":
        return "上游平台限流，请稍后重试"
    if reason == "UPSTREAM_UNAVAILABLE":
        return "上游暂不可达，请稍后重试"
    return "无权修复该仓库的托管"


def _repair_preserve_host_user_id(repo_key: str) -> str:
    """托管修复需求：修复托管不改托管归属。

    读取存量 host_user_id 失败时中止修复（503 可重试），禁止以空串进入
    add_managed_repo 的路径 A 写回（传 bot token 时会把 host_user_id 清空）。
    """
    try:
        from src.domains.mgmt.user.db import (
            get_managed_repo_owner_row_strict as _host_row,
        )
        return str((_host_row(repo_key) or {}).get("host_user_id") or "").strip()
    except Exception as _ph_exc:
        log.warning(f"repair_host: read existing host_user_id failed repo={repo_key}: "
                    f"{_ph_exc}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "REPO_OWNERSHIP_CHECK_UNAVAILABLE",
            "message": "读取托管归属失败，未执行修复，请稍后重试", "retryable": True})
