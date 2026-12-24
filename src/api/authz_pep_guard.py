"""PEP 守卫：把 deps 解析出的 user 映射成主体，调 authz_pep 并转成 HTTP 语义。

只做三件事：
1. 凭据 → (subject, actor, credential_type)；
2. 调 `authorize`（off / shadow / enforce）；
3. 不可用 → 503；deny → 403。**绝不把 auth 故障混成 403。**
"""

from __future__ import annotations

from fastapi import HTTPException

from src.api import authz_pep
from src.api.authz_pep import AuthzUnavailable


def subject_for(user: dict | None) -> tuple[str, str | None, dict]:
    """把 deps 的 user dict 映射成模型主体；映射不出来时不猜。"""
    data = user or {}
    auth = str(data.get("auth_type") or "")
    uid = str(data.get("id") or "")
    if auth == "session_token":
        return (f"agent:{data.get('session_key') or uid}", f"grape:{uid}",
                {"kind": "session", "tier": "write"})
    if auth == "api_key":
        return (f"key:{data.get('api_token_id') or uid}", None,
                {"kind": "key", "tier": "write"})
    if auth == "takeover":
        return f"grape:{uid}", None, {"kind": "takeover", "tier": "write"}
    if auth == "admin":
        # admin 控制台身份：与普通用户/服务主体分开，避免冒用 grape:<id>
        return f"admin:{uid}", None, {"kind": "admin", "tier": "write"}
    return f"grape:{uid}", None, {"kind": "jwt", "tier": "write"}


def _authorize(user: dict | None, capability: str, scope: str, *,
               fail_closed: bool = False) -> dict:
    subject, actor, credential = subject_for(user)
    try:
        if fail_closed:
            res = authz_pep.check(
                subject=subject, capability=capability, scope=scope,
                actor=actor, credential=credential,
            )
            ok = bool(res.get("allow"))
        else:
            ok, res = authz_pep.authorize(
                subject=subject, capability=capability, scope=scope,
                actor=actor, credential=credential,
            )
    except AuthzUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                    "message": str(exc)[:200], "capability": capability, "scope": scope},
        ) from exc
    if not ok:
        reason = res.get("reason") or "DENY"
        label = ""
        try:
            from src.domains.authz.service import cap_label_zh
            label = str(cap_label_zh(capability) or "")
        except Exception:  # noqa: BLE001 - message decoration only
            label = ""
        if capability:
            name = label or capability
            message = f"权限不足：缺少「{name}」权限"
            if label and label != capability:
                message += f"（{capability}）"
            message += "，请联系管理员授权"
        else:
            message = "权限不足：当前账号无权执行该操作"
        raise HTTPException(
            status_code=403,
            detail={"code": 403, "error_code": "PERMISSION_DENIED",
                    "message": message,
                    "reason": reason,
                    "capability": capability, "scope": scope},
        )
    return res


def _repo_key_candidates(owner: str, repo: str) -> tuple[str, str, list[str]]:
    """(owner, repo) → (规范 full_name, 规范 repo_key, 候选 repo_key 列表)。"""
    from src.kernel.repo_key import repo_key_candidates, to_repo_key

    bare = f"{owner}/{repo}"
    canonical = to_repo_key(bare)
    candidates = sorted({str(c).lower() for c in repo_key_candidates(canonical) if c})
    return bare.lower(), canonical.lower(), candidates


def _resolve_org_id(owner: str, repo: str) -> str:
    """VCS 命名空间 → 组织 id（org 绑定用的是 organization.id，不是 owner 名）。

    只解析已登记的团队组织（managed_repos.org_id 非空且非哨兵 0）；解析失败返回空串，
    由 :func:`resolve_scope` 再尝试个人空间，最终为空时调用方 fail-closed（禁止回退 owner 名）。
    """
    if not owner or not repo:
        return ""
    bare, _key, candidates = _repo_key_candidates(owner, repo)
    try:
        from src.api.db_setup import db, db_lock

        marks = ",".join("?" * len(candidates)) if candidates else "''"
        # 注意 SQL 优先级：OR 两侧都要限制 org_id，不能只限制右侧。
        sql = (
            "SELECT org_id FROM managed_repos "
            f"WHERE (LOWER(repo_key) IN ({marks}) OR LOWER(full_name)=?) "
            "AND COALESCE(org_id,'') NOT IN ('','0') LIMIT 1"
        )
        params = tuple(candidates) + (bare,)
        with db_lock:
            row = db.execute(sql, params).fetchone()
        value = str(row[0]).strip() if row and row[0] is not None else ""
        return "" if value == "0" else value
    except Exception:  # noqa: BLE001 —— 解析失败返回空串，调用方 fail-closed
        return ""


def _resolve_personal_org_id(owner: str, repo: str) -> str:
    """空 org_id 的仓库 → 托管人个人空间组织 id。

    归属只认 ``managed_repos.host_user_id``（托管事实），不使用
    ``user_repos.is_admin``（VCS 协作缓存，可能过期，不能当权限/归属依据）。
    解析失败/未找到返回空串，不按 VCS owner 名猜组织。
    """
    if not owner or not repo:
        return ""
    bare, _key, candidates = _repo_key_candidates(owner, repo)
    if not candidates:
        return ""
    try:
        from src.api.db_setup import db, db_lock

        marks = ",".join("?" * len(candidates))
        sql = (
            "SELECT o.id FROM managed_repos m "
            "JOIN organization o ON o.owner_id=m.host_user_id AND o.is_personal=1 "
            f"WHERE (LOWER(m.repo_key) IN ({marks}) OR LOWER(m.full_name)=?) "
            "AND COALESCE(m.org_id,'') IN ('','0') "
            "AND COALESCE(m.host_user_id,'')<>'' ORDER BY o.id LIMIT 1"
        )
        with db_lock:
            row = db.execute(sql, tuple(candidates) + (bare,)).fetchone()
        value = str(row[0]).strip() if row and row[0] is not None else ""
        return "" if value == "0" else value
    except Exception:  # noqa: BLE001
        return ""


def resolve_scope(owner: str, repo: str) -> str:
    """唯一的作用域算法：团队 org_id → 个人空间 org_id → 空串（fail-closed）。"""
    if not owner or not repo:
        return ""
    org_id = _resolve_org_id(owner, repo)
    if not org_id:
        org_id = _resolve_personal_org_id(owner, repo)
    return f"org:{org_id}/repo:{repo}" if org_id else ""


def resolve_repo_scope(repo_key: str) -> str:
    """repo_key → authz 作用域；解析不出返回空串，调用方不得再拼 org:<owner>。"""
    from src.kernel.repo_key import parse_repo_key

    try:
        _provider, owner, repo = parse_repo_key(repo_key)
    except Exception:  # noqa: BLE001
        return ""
    return resolve_scope(owner, repo)


def _unresolved_scope_error(capability: str = "") -> HTTPException:
    detail = {"code": 403, "error_code": "REPO_SCOPE_UNRESOLVED",
              "message": "无法解析仓库所属组织，拒绝访问"}
    if capability:
        detail["capability"] = capability
    return HTTPException(status_code=403, detail=detail)


def guard_repo(user: dict | None, capability: str, owner: str, repo: str, *,
               fail_closed: bool = False) -> dict:
    """纯 authz 守卫（管理面/兼容旧调用）；读业务统一走 deps.guard_repo_read。

    旧调用方在仓库未登记/解析失败时依赖 owner 名兜底，本函数保留该兼容行为；
    新读守卫解析不出 scope 一律 fail-closed。
    """
    scope = resolve_scope(owner, repo) or f"org:{owner}/repo:{repo}"
    return _authorize(user, capability, scope, fail_closed=fail_closed)


def guard_scope(user: dict | None, capability: str, scope: str, *,
                fail_closed: bool = False) -> dict:
    return _authorize(user, capability, scope, fail_closed=fail_closed)