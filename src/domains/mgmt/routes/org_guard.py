"""组织下派路由的权限判定收口（Issue #3832）。

下派接口的「谁可以做」单点在本模块：路由只保留组织前置检查（存在性、个人组织）
与业务调用，不再自行加 admin 前置——路由层 admin 拦截会先于矩阵判定把组织成员
挡在门外，使 `org_member × org:dispatch × create=allow(own_org)` 永不可达。

`legacy_decision` 是**本模块落地前的真实旧行为**（路由 `_require_admin`，admin
独占），只用于 shadow 对拍观测，不作为放行依据；矩阵侧放行条件（成员身份、
创建者归属）才是真值。分歧样本 = 旧行为 deny 而新语义 allow（或反之），对拍
时按两列标签求差即可得到分歧计数。

创建者归属缺失（历史批次未记录 created_by）时不放开创建者豁免：归属事实不可
知，只能退化为管理员侧判定，否则任何成员都能冒充他人批次的所有者。
"""
from __future__ import annotations

from fastapi import HTTPException

from src.domains.mgmt.org_dispatch import get_dispatch_creator
from src.domains.mgmt.routes.org_repos import _error
from src.domains.mgmt.user.org_db import get_member_role
from src.kernel import org_metrics

_ADMIN_SIDE_ROLES = ("owner", "admin")


def _role(user: dict, org_id: str) -> str:
    return get_member_role(str((user or {}).get("id") or ""), org_id)


def _is_admin_side(role: str) -> bool:
    return role in _ADMIN_SIDE_ROLES


def _deny(message: str) -> HTTPException:
    return _error(403, "PERMISSION_DENIED", message)


def _shadow(endpoint: str, legacy: str, decision: str) -> None:
    org_metrics.observe_authz_shadow(
        endpoint=endpoint, legacy=legacy, decision=decision)


def guard_dispatch_create(user: dict, org_id: str) -> str:
    """下派创建：组织成员（own_org）可建，非成员 403。

    旧行为是 admin 独占，故 legacy 由成员角色计算而非硬编码——组织成员建批次
    会产生 legacy=deny / decision=allow 的真实分歧样本，admin 建批次则是
    双侧 allow 的一致样本。
    """
    role = _role(user, org_id)
    legacy = "allow" if _is_admin_side(role) else "deny"
    decision = "allow" if role else "deny"
    _shadow("org_dispatch_create", legacy, decision)
    if decision == "deny":
        raise _deny("Not a member of this organization")
    return role


def _guard_dispatch_owner_action(user: dict, org_id: str, dispatch_id: str, *,
                                 endpoint: str, deny_message: str) -> None:
    """取消/重试共用判定：成员 ∧（创建者本人 ∨ 管理员侧）。

    管理侧 = 矩阵 `org:dispatch` 上 delete/run 格的持有者（org_admin 基线角色）；
    创建者豁免是资源归属事实，不由角色推导。非成员先于归属事实拒绝——否则
    跨组织创建者身份可绕过成员资格。
    """
    role = _role(user, org_id)
    if not role:
        _shadow(endpoint, "deny", "deny")
        raise _deny("Not a member of this organization")
    creator = get_dispatch_creator(org_id, dispatch_id)
    is_creator = bool(creator) and creator == str((user or {}).get("id") or "")
    is_admin_side = _is_admin_side(role)
    legacy = "allow" if is_admin_side else "deny"
    decision = "allow" if (is_creator or is_admin_side) else "deny"
    _shadow(endpoint, legacy, decision)
    if decision == "deny":
        raise _deny(deny_message)


def guard_dispatch_cancel(user: dict, org_id: str, dispatch_id: str) -> None:
    """下派取消：创建者本人可取消自己批次，管理员可代操作他人批次。"""
    _guard_dispatch_owner_action(
        user, org_id, dispatch_id,
        endpoint="org_dispatch_cancel",
        deny_message="Only the dispatch creator or an organization admin can cancel it")


def guard_dispatch_retry(user: dict, org_id: str, dispatch_id: str) -> None:
    """下派目标重试：与取消同一归属口径，动作格改为重派（run）。"""
    _guard_dispatch_owner_action(
        user, org_id, dispatch_id,
        endpoint="org_dispatch_retry",
        deny_message="Only the dispatch creator or an organization admin can retry it")
