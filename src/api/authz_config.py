"""BFF · 权限配置面路由（浏览器 → mgmt 内 authz）。

边界：
- 浏览器不直连 auth；本层用登录态调用进程内 authz；
- 只做「读配置 / 写配置 / 解释」，判定由 PEP 的 check 负责；
- 失败统一：auth 不可用 503、无权限 403、参数错 400。
"""

from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.api import authz_local
from src.api.authz_pep import AuthzUnavailable
from src.api.authz_pep_guard import guard_scope
from src.api.deps import get_current_user_or_api_key, require_jwt_only

# <undecided: 需要绑定规模实测>；未配置时不设上限。
def _env_positive_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
        return value if value > 0 else None
    except ValueError:
        return None


BINDING_SIMULATION_LIMIT = _env_positive_int("GRAPE_AUTHZ_BINDING_SIMULATION_LIMIT")
BINDING_LIST_LIMIT = _env_positive_int("GRAPE_AUTHZ_BINDING_LIST_LIMIT")
# <undecided: 需要角色能力批量查询规模实测>；未配置时不设上限。
ROLE_CAPABILITIES_BATCH_LIMIT = _env_positive_int(
    "GRAPE_AUTHZ_ROLE_CAPABILITIES_BATCH_LIMIT"
)

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/authz", tags=["authz"])


def _operator_id(user: dict) -> str:
    return str(user.get("id") or user.get("username") or "")


def _org(org_id: str) -> str:
    return f"org:{org_id or 'unknown'}"


def _run(fn):
    try:
        return fn()
    except HTTPException:
        raise
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error_code": str(exc)[:120]})
    except AuthzUnavailable as exc:
        return JSONResponse(status_code=503, content={
            "error_code": "AUTHZ_UNAVAILABLE", "message": str(exc)[:200],
        })


class BindingOp(BaseModel):
    op: str
    subject: str
    bundle: str
    scope: str
    exclusions: list[str] | None = None
    valid_until: float | None = None
    org_id: str = ""
    granted_by: str = "system"


class BundleUpsert(BaseModel):
    code: str
    org_id: str = ""
    selector: dict | None = None
    capabilities: list[str] | None = None


class OrgDefault(BaseModel):
    org_id: str
    mode: str


class SubjectUpsert(BaseModel):
    external_ref: str
    kind: str = "service"
    org_id: str = ""


class KeyGrant(BaseModel):
    org_id: str
    scope: str
    capabilities: list[str] = []


@router.get("/api-tokens", operation_id="authz_api_tokens",
            summary="List user API tokens")
def api_tokens(user: dict = Depends(get_current_user_or_api_key)):
    def run():
        from src.api.db_setup import db, db_lock

        with db_lock:
            rows = db.execute(
                "SELECT id, name, created_at FROM api_tokens WHERE user_id=? AND revoked=0 ORDER BY id DESC",
                (str(user.get("id") or ""),),
            ).fetchall()
        return {"items": [{"id": str(r[0]), "name": str(r[1] or ""),
                           "created_at": str(r[2] or "")} for r in rows]}

    return _run(run)


@router.get("/repos", operation_id="authz_repos",
            summary="List authorized repositories")
def repos(org_id: str, user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.member.read", _org(org_id), fail_closed=True)
        from src.domains.mgmt.user.org_db import is_org_personal

        if is_org_personal(org_id):
            # 个人空间：展示该用户全部可见托管仓（含已关联团队），scope 取统一解析。
            from src.domains.mgmt.user import db as user_db

            rows = user_db.get_managed_repos(user["id"], org_id=org_id, personal_org=True)
            from src.api.authz_pep_guard import resolve_repo_scope
            items, seen = [], set()
            for r in rows:
                name = str(r.get("repo_name") or "").split("/")[-1]
                if not name or name in seen:
                    continue
                rk = str(r.get("repo_key") or "")
                scope = resolve_repo_scope(rk) if rk else ""
                items.append({"name": name, "repo_key": rk,
                              "scope": scope or f"org:{org_id}/repo:{name}"})
                seen.add(name)
            return {"items": items}
        from src.api.db_setup import db, db_lock
        from src.api.authz_pep_guard import resolve_repo_scope

        with db_lock:
            rows = db.execute(
                "SELECT DISTINCT repo_key, repo_name FROM managed_repos"
                " WHERE org_id=? ORDER BY repo_name",
                (org_id,),
            ).fetchall()
        items = []
        for r in rows:
            if not r or not r[1]:
                continue
            rk = str(r[0] or "")
            name = str(r[1])
            items.append({"name": name, "repo_key": rk,
                          "scope": resolve_repo_scope(rk) if rk else f"org:{org_id}/repo:{name}"})
        return {"items": items}

    return _run(run)


@router.post("/subjects/upsert", operation_id="authz_subject_upsert",
             summary="Upsert authz subject")
def subject_upsert(req: SubjectUpsert, user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.member.grant", _org(req.org_id), fail_closed=True)
        return authz_local.upsert_subject(req.external_ref, req.kind)

    return _run(run)


@router.put("/api-keys/{token_id}/grants", operation_id="authz_api_key_grants",
            summary="Update API key capability grants")
def api_key_grants(token_id: str, req: KeyGrant, user: dict = Depends(get_current_user_or_api_key)):
    """原子保存某个 API Key 在一个作用域上的能力项；空集 = 撤销。

    每个 scope 使用独立内部 bundle（key-<token>-<scope hash>），否则同一 Key
    在多仓库/多组织上的不同能力会互相覆盖。
    """
    def run():
        # API Key 权限是用户自助配置：只允许本人 JWT，且只能操作自己的 Key。
        # 不能用 org.member.grant，否则没有组织权限的用户无法管理自己的 Key；
        # 也不能用 API Key 自身调用，否则 Key 可以给自己扩权。
        if str(user.get("auth_type") or "") != "jwt":
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "API_KEY_MANAGEMENT_REQUIRES_JWT",
                "message": "API Key 权限只能由已登录用户本人配置",
            })
        uid = str(user.get("id") or "")
        from src.api.db_setup import db, db_lock
        with db_lock:
            owner_row = db.execute(
                "SELECT user_id FROM api_tokens WHERE id=? AND revoked=0", (token_id,)
            ).fetchone()
        if not owner_row or str(owner_row[0]) != uid:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "API_KEY_NOT_OWNED",
                "message": "只能配置自己的 API Key",
            })
        ref = f"key:{token_id}"
        caps = [str(c) for c in (req.capabilities or []) if str(c)]
        # 委托上限：Key 的能力不得超过所有者本人在同 scope 的能力。
        for cap in caps:
            eff = authz_local.get_effective(subject=f"grape:{uid}", capability=cap, scope=req.scope)
            if not eff.get("allow"):
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "CAPABILITY_EXCEEDS_OWNER",
                    "message": f"不能授予自己不具备的能力: {cap}",
                    "capability": cap, "scope": req.scope,
                })
        import hashlib

        suffix = hashlib.sha1(str(req.scope or "").encode("utf-8")).hexdigest()[:10]
        code = f"key-{token_id}-{suffix}"
        legacy_code = f"key-{token_id}"
        authz_local.upsert_subject(ref, "service")
        if not caps:
            for bundle in (code, legacy_code):
                try:
                    authz_local.revoke(subject=ref, bundle=bundle, scope=req.scope,
                                       org_id=req.org_id, operator_id=_operator_id(user),
                                       operator_type="user", operator_source="jwt")
                except ValueError:
                    pass
            return {"revoked": True, "bundle": code}
        authz_local.upsert_role(code, req.org_id, {"capabilities": caps})
        try:
            authz_local.revoke(subject=ref, bundle=code, scope=req.scope,
                               org_id=req.org_id, operator_id=_operator_id(user),
                               operator_type="user", operator_source="jwt")
        except ValueError:
            pass
        granted = authz_local.grant(subject=ref, bundle=code, scope=req.scope,
                                    org_id=req.org_id, granted_by=str(user.get("id") or ""))
        if legacy_code != code:
            try:
                authz_local.revoke(subject=ref, bundle=legacy_code, scope=req.scope,
                                   org_id=req.org_id, operator_id=_operator_id(user),
                                   operator_type="user", operator_source="jwt")
            except ValueError:
                pass
        return {"revoked": False, "granted": granted, "capabilities": caps, "bundle": code}

    return _run(run)


@router.get("/capabilities", operation_id="authz_capabilities",
            summary="List authz capabilities")
def capabilities(domain: str = "", user: dict = Depends(get_current_user_or_api_key)):
    def run():
        return {"items": authz_local.list_capabilities(domain)}

    return _run(run)


@router.get("/roles", operation_id="authz_roles", summary="List authz roles")
def roles(org_id: str = "", user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.member.read", _org(org_id), fail_closed=True)
        keep = {"personal-owner", "org-owner", "org-admin", "org-member",
                "repo-viewer", "repo-developer", "repo-maintainer", "repo-admin"}
        roles = authz_local.list_roles(org_id)
        custom_codes = [
            str(r.get("code") or "") for r in roles
            if not r.get("is_system")
            and not str(r.get("code") or "").startswith(("key-", "platform-"))
        ]
        details: dict = {}
        if custom_codes:
            try:
                details = authz_local.role_capabilities_batch(custom_codes, org_id) or {}
            except Exception as exc:  # noqa: BLE001 - 单角色能力明细不可用降级为 unknown
                logger.warning(
                    "authz roles capability details unavailable org=%s codes=%d: %s",
                    org_id, len(custom_codes), exc,
                )
                details = {}
        items = []
        for r in roles:
            code = str(r.get("code") or "")
            if code.startswith("key-") or code.startswith("platform-"):
                continue
            if r.get("is_system") and code not in keep:
                continue
            if not r.get("is_system"):
                if code not in details:
                    r["role_domain"] = "unknown"
                else:
                    caps = (details.get(code) or {}).get("items") or []
                    domains = {str(c.get("domain") or "") for c in caps if c.get("domain")}
                    r["role_domain"] = ("org" if domains == {"org"}
                                        else "repo" if domains == {"repo"}
                                        else "mixed" if domains else "empty")
            else:
                r["role_domain"] = ("org" if code.startswith(("org-", "personal-"))
                                    else "repo")
            items.append(r)
        return {"items": items}

    return _run(run)


@router.get("/members", operation_id="authz_members",
            summary="List organization members")
def members(org_id: str, user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.member.read", _org(org_id), fail_closed=True)
        from src.api.db_setup import db, db_lock

        with db_lock:
            rows = db.execute(
                "SELECT m.user_id AS user_id, a.username AS username, m.role AS role"
                " FROM org_member m LEFT JOIN grape_accounts a ON a.id=m.user_id"
                " WHERE m.org_id=? ORDER BY m.role, a.username",
                (org_id,),
            ).fetchall()
        items = []
        for r in rows:
            items.append({"user_id": str(r[0] or ""), "username": str(r[1] or ""),
                          "role": str(r[2] or "member")})
        return {"items": items}

    return _run(run)


@router.get("/roles/{role_id}/capabilities", operation_id="authz_role_capabilities",
            summary="Get role capabilities")
def role_capabilities(role_id: str, org_id: str = "",
                      user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.member.read", _org(org_id), fail_closed=True)
        return authz_local.role_capabilities(role_id, org_id)

    return _run(run)


@router.get("/role-capabilities-batch", operation_id="authz_role_capabilities_batch",
            summary="Batch get role capabilities")
def role_capabilities_batch(codes: str = "", org_id: str = "",
                            user: dict = Depends(get_current_user_or_api_key)):
    """一次返回多个角色的能力详情，避免前端逐角色请求扇出。"""
    def run():
        guard_scope(user, "org.member.read", _org(org_id), fail_closed=True)
        wanted = list(dict.fromkeys(c.strip() for c in codes.split(",") if c.strip()))
        limit = ROLE_CAPABILITIES_BATCH_LIMIT
        if limit is not None and len(wanted) > limit:
            raise ValueError(f"ROLE_BATCH_LIMIT_EXCEEDED:{limit}")
        if not wanted:
            return {"items": {}}
        try:
            items = authz_local.role_capabilities_batch(wanted, org_id)
        except ValueError:
            raise
        except Exception:
            logger.exception(
                "authz role capabilities batch failed org=%s count=%d",
                org_id, len(wanted),
            )
            raise HTTPException(status_code=503, detail={
                "error_code": "AUTHZ_CAPABILITIES_UNAVAILABLE",
                "message": "capability lookup failed",
            })
        return {"items": items}

    return _run(run)


@router.get("/key-bindings", operation_id="authz_key_bindings",
            summary="List API key bindings")
def key_bindings(user: dict = Depends(get_current_user_or_api_key)):
    """一次返回当前用户 API Key 的全部绑定，供前端在内存分组，替代逐 Key 请求。"""
    def run():
        from src.api.db_setup import db, db_lock

        with db_lock:
            rows = db.execute(
                "SELECT id FROM api_tokens WHERE user_id=? AND revoked=0",
                (str(user.get("id") or ""),),
            ).fetchall()
        refs = sorted({f"key:{r[0]}" for r in rows})
        if not refs:
            return {"items": []}
        items = authz_local.list_bindings_for_subjects(refs, limit=BINDING_LIST_LIMIT,
                                                       with_capabilities=True)
        return {"items": items}

    return _run(run)


@router.put("/roles/{role_id}", operation_id="authz_role_upsert",
            summary="Upsert authz role")
def role_upsert(role_id: str, req: BundleUpsert,
                user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.role.grant", _org(req.org_id), fail_closed=True)
        return authz_local.upsert_role(role_id, req.org_id, req.selector, req.capabilities)

    return _run(run)


@router.delete("/roles/{role_id}", operation_id="authz_role_delete",
               summary="Delete authz role")
def role_delete(role_id: str, org_id: str = "",
                user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.role.grant", _org(org_id), fail_closed=True)
        return authz_local.delete_role(role_id, org_id)

    return _run(run)


class SimulateBody(BaseModel):
    subject: str
    scope: str
    add_bundles: list[str] = []
    remove_bundles: list[str] = []


@router.post("/simulate", operation_id="authz_simulate",
             summary="Simulate permission change impact")
def simulate(req: SimulateBody, user: dict = Depends(get_current_user_or_api_key)):
    """权限变更影响模拟（只读，不写绑定）。"""
    def run():
        guard_scope(user, "org.member.read", req.scope, fail_closed=True)
        from scripts.authz_simulate import simulate as _sim

        return _sim(req.subject, req.scope, req.add_bundles, req.remove_bundles)

    return _run(run)


class SimulateRoleBody(BaseModel):
    role_code: str
    org_id: str = ""
    capabilities: list[str] = []


class SimulateKeyBody(BaseModel):
    key_id: str
    scope: str
    capabilities: list[str] = []


@router.post("/simulate-role", operation_id="authz_simulate_role",
             summary="Simulate role capability change impact")
def simulate_role(req: SimulateRoleBody, user: dict = Depends(get_current_user_or_api_key)):
    """角色能力变更影响：遍历该角色 active 绑定，返回受影响主体与能力增减。"""
    def run():
        guard_scope(user, "org.role.grant", _org(req.org_id), fail_closed=True)
        from src.domains.authz import service

        old = {c.get("code") for c in
               ((authz_local.role_capabilities(req.role_code, req.org_id) or {}).get("items") or [])
               if c.get("code")}
        new = set(req.capabilities or [])
        bindings = [b for b in service.list_bindings(limit=BINDING_SIMULATION_LIMIT)
                    if b.get("bundle_code") == req.role_code and b.get("status") == "active"]
        pairs = [(str(b.get("subject_id") or ""), str(b.get("scope_ref") or ""))
                 for b in bindings]
        caps_by_pair = service.caps_for_pairs(pairs)
        added: set[str] = set()
        removed: set[str] = set()
        subjects = set()
        for b in bindings:
            subjects.add(b.get("subject_ref"))
            pair = (str(b.get("subject_id") or ""), str(b.get("scope_ref") or ""))
            current = caps_by_pair.get(pair, set())
            after = (current - old) | new
            added |= after - current
            removed |= current - after
        return {"affected_subjects": len(subjects), "added": sorted(added),
                "removed": sorted(removed), "dry_run": True}

    return _run(run)


@router.post("/simulate-key", operation_id="authz_simulate_key",
             summary="Simulate API key capability change impact")
def simulate_key(req: SimulateKeyBody, user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.member.read", req.scope, fail_closed=True)
        from src.domains.authz import service

        sub = service.get_subject(f"key:{req.key_id}")
        if not sub:
            return {"allow": False, "reason": "SUBJECT_NOT_FOUND", "added": [], "removed": []}
        current = set(service.caps_for(sub["id"], req.scope))
        after = set(req.capabilities or [])
        return {"allow": True, "added": sorted(after - current),
                "removed": sorted(current - after), "dry_run": True}

    return _run(run)


@router.get("/my-roles", operation_id="authz_my_roles",
            summary="Get current user roles")
def my_roles(org_id: str = "", user: dict = Depends(get_current_user_or_api_key)):
    """当前用户在某组织的主角色 + 自定义角色（侧栏展示用，只读）。"""
    def run():
        if not org_id:
            return {"primary": "", "roles": []}
        subject_ref = f"grape:{user.get('id') or ''}"
        bindings = authz_local.list_bindings(scope_ref=f"org:{org_id}", subject_ref=subject_ref)
        active = [b for b in bindings if str(b.get("status") or "") == "active"]
        codes = {str(b.get("bundle_code") or "") for b in active}
        primary = next((c for c in ("org-owner", "org-admin", "org-member") if c in codes), "")
        names = {str(r.get("code") or ""): str(r.get("name_zh") or r.get("code") or "")
                 for r in authz_local.list_roles(org_id)}
        roles = [{"code": c, "name": names.get(c, c)}
                 for c in sorted(codes) if c and not c.startswith("key-")]
        return {"primary": primary, "primary_name": names.get(primary, primary), "roles": roles}

    return _run(run)


@router.get("/my-bindings", operation_id="authz_my_bindings",
            summary="Get current user bindings")
def my_bindings(user: dict = Depends(get_current_user_or_api_key)):
    """当前用户自己的有效绑定；登录即可读，不要求组织管理能力。"""
    def run():
        subject_ref = f"grape:{user.get('id') or ''}"
        raw = authz_local.list_bindings(subject_ref=subject_ref)
        seen: set = set()
        names: dict = {}
        cap_cache: dict = {}
        items = []
        for b in raw:
            if str(b.get("status") or "") != "active":
                continue
            key = (str(b.get("scope_ref") or ""), str(b.get("bundle_code") or ""))
            if key in seen:
                continue
            seen.add(key)
            scope = key[0]
            org_id = ""
            if scope.startswith("org:"):
                org_id = scope[4:].split("/repo:", 1)[0]
            if org_id and org_id not in names:
                names[org_id] = {str(r.get("code") or ""): str(r.get("name_zh") or r.get("code") or "")
                                 for r in authz_local.list_roles(org_id)}
            b["bundle_name"] = names.get(org_id, {}).get(key[1], key[1])
            b["granted_by"] = str(b.get("granted_by") or "")
            b["scope_org"] = ""
            b["scope_repo"] = ""
            if org_id:
                try:
                    from src.domains.mgmt.user.org_db import get_org
                    b["scope_org"] = str((get_org(org_id) or {}).get("name") or "")
                except Exception:  # noqa: BLE001
                    b["scope_org"] = ""
                if "/repo:" in scope:
                    b["scope_repo"] = scope.split("/repo:", 1)[1]
            cap_key = (org_id, key[1])
            if cap_key not in cap_cache:
                try:
                    cap_cache[cap_key] = (authz_local.role_capabilities(key[1], org_id) or {}).get("items") or []
                except Exception:  # noqa: BLE001
                    cap_cache[cap_key] = []
            b["capabilities"] = [
                {"code": c.get("code"), "name_zh": c.get("name_zh") or c.get("code"),
                 "domain": c.get("domain") or ""}
                for c in cap_cache[cap_key]
            ]
            items.append(b)
        return {"items": items}

    return _run(run)


def _self_subject_read(user: dict, subject_ref: str) -> bool:
    """无作用域列绑定只允许本人 JWT 读本人主体（含本人 API Key）的自助路径。"""
    if str(user.get("auth_type") or "") != "jwt" or not subject_ref:
        return False
    uid = str(user.get("id") or "")
    if not uid:
        return False
    if subject_ref == f"grape:{uid}":
        return True
    if subject_ref.startswith("key:"):
        token_id = subject_ref.split(":", 1)[1]
        from src.api.db_setup import db, db_lock

        with db_lock:
            row = db.execute(
                "SELECT user_id FROM api_tokens WHERE id=? AND revoked=0", (token_id,)
            ).fetchone()
        return bool(row and str(row[0]) == uid)
    return False


@router.get("/bindings", dependencies=[Depends(require_jwt_only)],
            operation_id="authz_bindings", summary="List authz bindings")
def bindings(scope_ref: str = "", subject_ref: str = "", status: str = "",
             scope_prefix: str = "", user: dict = Depends(get_current_user_or_api_key)):
    def run():
        scope = scope_prefix or scope_ref
        if scope:
            guard_scope(user, "org.member.grant", scope, fail_closed=True)
        elif not _self_subject_read(user, subject_ref):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SCOPE_REQUIRED",
                "message": "列出绑定需要 scope_ref/scope_prefix；无作用域仅可查看本人主体",
            })
        items = authz_local.list_bindings(scope_ref, subject_ref, limit=BINDING_LIST_LIMIT)
        if scope_prefix:
            items = [i for i in items if str(i.get("scope_ref") or "").startswith(scope_prefix)]
        if status:
            items = [i for i in items if str(i.get("status") or "") == status]
        return {"items": items}

    return _run(run)


@router.post("/bindings", dependencies=[Depends(require_jwt_only)],
             operation_id="authz_bindings_create",
             summary="Grant or revoke authz binding")
def bindings_op(req: BindingOp, user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.member.grant", req.scope, fail_closed=True)
        if req.op == "revoke":
            return authz_local.revoke(subject=req.subject, bundle=req.bundle,
                                      scope=req.scope, org_id=req.org_id,
                                      operator_id=_operator_id(user),
                                      operator_type="user", operator_source="jwt")
        # 角色域必须与作用域一致：组织级作用域不能授仓库角色，反之亦然。
        # 个人空间是组织作用域携带仓库读基线，允许其保留 repo 角色（仍不经 API 授 owner）。
        org_scope_id = req.org_id
        if not org_scope_id and str(req.scope).startswith("org:"):
            org_scope_id = str(req.scope)[4:].split("/repo:", 1)[0]
        personal_org = False
        if req.scope.startswith("org:") and "/repo:" not in req.scope and str(req.bundle).startswith("repo-"):
            try:
                from src.domains.mgmt.user.org_db import is_org_personal
                personal_org = bool(org_scope_id and is_org_personal(org_scope_id))
            except Exception:  # noqa: BLE001
                personal_org = False
        if "/repo:" not in req.scope and str(req.bundle).startswith("repo-") and not personal_org:
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "BUNDLE_SCOPE_MISMATCH",
                "message": "仓库角色必须授到 org:<id>/repo:<name> 作用域",
            })
        if "/repo:" in req.scope and str(req.bundle).startswith(("org-", "personal-")):
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "BUNDLE_SCOPE_MISMATCH",
                "message": "组织角色不能授到仓库作用域",
            })
        if req.bundle in ("org-owner", "personal-owner"):
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "OWNER_TRANSFER_REQUIRED",
                "message": "Owner can only be changed through organization ownership transfer",
            })
        return authz_local.grant(subject=req.subject, bundle=req.bundle, scope=req.scope,
                               exclusions=req.exclusions, org_id=req.org_id,
                               granted_by=str(user.get("id") or ""), valid_until=req.valid_until)

    return _run(run)


@router.get("/org-default", operation_id="authz_org_default_get",
            summary="Get organization default permission mode")
def org_default(org_id: str, user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.member.read", _org(org_id), fail_closed=True)
        return authz_local.get_org_default(org_id)

    return _run(run)


@router.put("/org-default", operation_id="authz_org_default_put",
            summary="Set organization default permission mode")
def org_default_put(req: OrgDefault, user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.settings.write", _org(req.org_id), fail_closed=True)
        return authz_local.set_org_default(req.org_id, req.mode)

    return _run(run)


@router.get("/effective", operation_id="authz_effective",
            summary="Explain effective permission")
def effective(subject: str, capability: str, scope: str, actor: str = "",
              credential_kind: str = "jwt", tier: str = "write",
              user: dict = Depends(get_current_user_or_api_key)):
    def run():
        if not (_self_subject_read(user, subject)
                and (not actor or _self_subject_read(user, actor))):
            guard_scope(user, "org.member.read", scope, fail_closed=True)
        return authz_local.get_effective(subject=subject, capability=capability, scope=scope,
                                       actor=actor, credential_kind=credential_kind, tier=tier)

    return _run(run)


@router.get("/decisions", operation_id="authz_decisions",
            summary="List authz decisions")
def decisions(scope: str = "", reason: str = "", subject_ref: str = "",
              limit: int | None = None,
              user: dict = Depends(get_current_user_or_api_key)):
    def run():
        guard_scope(user, "org.audit.read", scope or _org(""), fail_closed=True)
        return {"items": authz_local.get_decisions(
            scope=scope, reason=reason, subject_ref=subject_ref, limit=limit)}

    return _run(run)