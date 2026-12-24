from __future__ import annotations

import logging

log = logging.getLogger(__name__)


class PlatformScanError(RuntimeError):
    pass


def listable_repo_providers() -> set[str]:
    try:
        from src.domains.runtime.public import list_vcs_platforms
        return set(list_vcs_platforms())
    except Exception as e:
        raise PlatformScanError(f"platform directory unavailable: {e}") from e


def declared_platform_providers(user_id) -> frozenset[str]:
    from src.domains.mgmt.auth.grape_account_db import list_platform_links

    _listable = listable_repo_providers()
    try:
        links = list_platform_links(user_id, strict=True)
    except Exception as e:
        raise PlatformScanError(f"identity/pat scan failed: {e}") from e
    return frozenset(
        str(i.get("provider") or "") for i in (links or [])
        if str(i.get("provider") or "") in _listable
    )
