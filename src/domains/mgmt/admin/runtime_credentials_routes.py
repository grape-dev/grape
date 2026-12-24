"""管理台全局设备凭据控制台路由（Issue #4422 管理台 UI 通道）。

[架构守护 3.0 · #2644 A8 整改] 按 admin 包既有 `include_router` 子路由范式
独立成模块，不再向 1145 行的 routes.py 单体追加；跨域取数走 runtime 域
public 原语（A11），吊销走 settings 侧显式 admin_override 能力参数（A9，
不伪造 owner 身份、confirm 透传保留沙箱 409 门禁与二次确认）。
"""
from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from src.api.deps import require_admin
from src.kernel.config import log

router = APIRouter(prefix="/runtime-credentials", tags=["admin-global-credentials"])


class GlobalCredBody(BaseModel):
    """小管理台发放全局级 worker 设备凭据（Issue #4422 global 收口的管理台 UI 通道）。"""
    name: str = ""
    cred_type: str = "worker"   # worker / sandbox（sandbox 需另传平台参数走完整端点）


class RevokeBody(BaseModel):
    # [A9 整改] confirm 从请求体透传：活跃沙箱凭据吊销保留 409 门禁 + 二次确认语义
    confirm: bool = False


@router.post("/global", operation_id="admin_global_credential_issue",
             summary="Issue a global-scope runtime credential (admin console only)")
@audited
def admin_issue_global_credential(body: GlobalCredBody, admin: dict = Depends(require_admin)):
    """管理台发放全局级凭据：薄转发到 settings.create_runtime_credential。

    管理台身份（token_type='admin'）构造后直调，完整复用既有链路：
    global 闸（admin 放行）→ admin: 前缀 owner → org_id='' 落库 → 发放审计
    runtime_credential_issued → 惰性计数。
    """
    from src.domains.mgmt.routes.settings import RuntimeCredBody, create_runtime_credential
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "NAME_REQUIRED",
                          "message": "credential name is required"})
    # [B2 整改] 长度上限与 settings 端点同口径（仅非空，DB 列为无界 TEXT）——
    # 不在管理台侧引入第二套上限分叉；如需收紧须两端（DB 列宽+双端点）同批落。
    cred_type = (body.cred_type or "worker").strip().lower()
    if cred_type not in ("worker",):
        # sandbox 类型需要平台/endpoint 等参数面，走完整 settings 端点（同样 admin 可达）
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "WORKER_ONLY",
                          "message": "admin console issues worker credentials only; use the settings endpoint for sandbox credentials"})
    inner = RuntimeCredBody(name=name, scope="global", cred_type=cred_type)
    admin_user = {"id": admin.get("id"), "username": admin.get("username") or "",
                  "token_type": "admin", "org_id": "", "org_role": "admin"}
    return create_runtime_credential(inner, user=admin_user)


@router.get("/global", operation_id="admin_global_credentials_list",
            summary="List global-scope runtime credentials (admin console only)")
def admin_list_global_credentials(admin: dict = Depends(require_admin)):
    """管理台列出全局级凭据（不含 token 材料），供吊销面板使用。

    复用 runtime 域 `list_runtime_credentials` 读原语行过滤 scope=global；
    在线引擎数走 `count_online_engines_by_credential` public 聚合原语
    （锁外只读连接，A11：不在 mgmt 路由直开 runtime 域连接）。
    """
    from src.domains.runtime.public import (count_online_engines_by_credential,
                                            list_runtime_credentials)
    rows = [r for r in list_runtime_credentials() if r.get("scope") == "global"]
    counts = count_online_engines_by_credential()
    for r in rows:
        r["online_engines"] = counts.get(int(r.get("id") or 0), 0)
    return {"credentials": rows}


@router.post("/global/{cid}/revoke", operation_id="admin_global_credential_revoke",
             summary="Revoke a global-scope runtime credential (admin console only)")
@audited
def admin_revoke_global_credential(cid: int, body: RevokeBody = None,
                                   admin: dict = Depends(require_admin)):
    """管理台吊销全局级凭据：删除凭据行 + 级联清理（复用 settings revoke 全链）。

    [A9 整改] 以显式 `admin_override=True` 能力参数放行 owner 校验（管理员鉴权
    已由 require_admin 完成），operator 传管理员标识供 C7 强制吊销审计归属；
    confirm 从请求体透传——global sandbox 凭据带活跃平台箱时保留 409 门禁
    与「二次确认后强制吊销」语义，不再硬编码跳过。只允许吊销 scope=global
    的行，user/repo 凭据仍属用户自治（settings 端点 owner 自吊销）。
    """
    from src.domains.mgmt.routes.settings import _revoke_runtime_credential_impl
    from src.domains.runtime.public import list_runtime_credentials
    _rows = [r for r in list_runtime_credentials() if int(r.get("id") or 0) == int(cid)]
    _row = _rows[0] if _rows else None
    if not _row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
                          "message": "credential not found"})
    if str(_row.get("scope") or "") != "global":
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "GLOBAL_ONLY",
                          "message": "admin console revokes global-scope credentials only; "
                                     "user/repo credentials are revoked by their owner"})
    out = _revoke_runtime_credential_impl(cid, confirm=bool(body and body.confirm), user={"id": admin.get("id"),
                          "username": admin.get("username") or "", "token_type": "admin"},
                          admin_override=True, operator=admin.get("id") or "")
    # 吊销审计：管理台动作必须可归因
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_revoked", operator_id=admin["id"], user_id=str(admin.get("id") or ""),
                  detail={"cred_id": str(cid), "scope": "global",
                          "proxy_owner": str(_row.get("owner") or ""), "admin_revoked": True})
    except Exception as _ae:  # noqa: BLE001 - 审计失败不阻断（吊销已生效）
        log.warning("runtime credential revoke audit failed: %s", _ae)
    return out
