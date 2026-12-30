from __future__ import annotations

from typing import Any

FETCH_ARCHIVE = "fetch_archive"
PERMISSION_PROBE = "permission_probe"
ASSIGNEE_MEMBER_CHECK = "assignee_member_check"

_ADAPTER_ATTRS = {
    FETCH_ARCHIVE: "supports_fetch_archive",
    PERMISSION_PROBE: "supports_permission_probe",
    ASSIGNEE_MEMBER_CHECK: "supports_assignee_member_check",
}


def _adapter(provider: str) -> Any:
    try:
        from .factory import resolve_provider

        return resolve_provider(str(provider or "").strip().lower())
    except Exception:
        return None


def supports(provider: str, capability: str) -> bool:
    attr = _ADAPTER_ATTRS.get(capability)
    if not attr:
        return False
    adapter = _adapter(provider)
    if adapter is None:
        return False
    return bool(getattr(adapter, attr, False))


def can_fetch_archive(provider: str) -> bool:
    return supports(provider, FETCH_ARCHIVE)


def can_probe_permission(provider: str) -> bool:
    return supports(provider, PERMISSION_PROBE)


def can_check_assignee_member(provider: str) -> bool:
    return supports(provider, ASSIGNEE_MEMBER_CHECK)


def fetch_archive(provider: str, owner: str, repo: str, branch: str = "",
                  token: str = "") -> dict:
    adapter = _adapter(provider)
    fn = getattr(adapter, FETCH_ARCHIVE, None)
    if not callable(fn):
        return {"ok": False, "unsupported": True,
                "error": f"该平台暂不支持来源归档读取: {provider}"}
    return fn(owner, repo, branch, token)


def unsupported_message(provider: str, capability: str = FETCH_ARCHIVE) -> str:
    if capability == FETCH_ARCHIVE:
        return f"该平台暂不支持来源校验（{provider}）"
    return f"该平台暂不支持该能力（{provider} / {capability}）"

def role_allows_host(provider: str, role: str) -> bool:
    adapter = _adapter(provider)
    if adapter is not None and callable(getattr(adapter, "role_allows_host", None)):
        return bool(adapter.role_allows_host(role))
    roles = getattr(adapter, "host_roles", None) or frozenset({"admin", "owner"})
    return str(role or "").strip().lower() in roles


def role_allows_admin(provider: str, role: str) -> bool:
    adapter = _adapter(provider)
    if adapter is not None and callable(getattr(adapter, "role_allows_admin", None)):
        return bool(adapter.role_allows_admin(role))
    roles = getattr(adapter, "admin_roles", None) or frozenset({"admin", "owner"})
    return str(role or "").strip().lower() in roles

