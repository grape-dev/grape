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
    role = _role(user, org_id)
    legacy = "allow" if _is_admin_side(role) else "deny"
    decision = "allow" if role else "deny"
    _shadow("org_dispatch_create", legacy, decision)
    if decision == "deny":
        raise _deny("Not a member of this organization")
    return role


def _guard_dispatch_owner_action(user: dict, org_id: str, dispatch_id: str, *,
                                 endpoint: str, deny_message: str) -> None:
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
    _guard_dispatch_owner_action(
        user, org_id, dispatch_id,
        endpoint="org_dispatch_cancel",
        deny_message="Only the dispatch creator or an organization admin can cancel it")


def guard_dispatch_retry(user: dict, org_id: str, dispatch_id: str) -> None:
    _guard_dispatch_owner_action(
        user, org_id, dispatch_id,
        endpoint="org_dispatch_retry",
        deny_message="Only the dispatch creator or an organization admin can retry it")
