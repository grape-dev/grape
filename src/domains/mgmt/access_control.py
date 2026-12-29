from __future__ import annotations


def authz_mode() -> str:
    """Expose the active authz PEP mode to domain layers through mgmt.public."""
    from src.api import authz_pep
    return authz_pep.mode()


def check_repo_write_access(user: dict, repo_key: str, capability: str = "") -> None:
    """Domain-facing facade for the repo write authorization primitive."""
    from src.api.deps import check_repo_write_access as _impl
    return _impl(user, repo_key, capability)


def check_runtime_owner_or_admin(runtime_id: int, user: dict) -> dict:
    """Domain-facing facade for runtime owner/platform-admin authorization."""
    from src.api.deps import check_runtime_owner_or_admin as _impl
    return _impl(runtime_id, user)