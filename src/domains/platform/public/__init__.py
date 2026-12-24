from __future__ import annotations


def is_table_backed() -> bool:
    from src.domains.platform.importer import is_table_backed as _impl

    return _impl()


def bump_epoch() -> int:
    from src.domains.platform.importer import bump_epoch as _impl

    return _impl()




def hosting_providers() -> frozenset:
    from src.domains.platform.capabilities import hosting_providers as _impl

    return _impl()


def known_providers() -> set:
    from src.domains.platform.capabilities import known_providers as _impl

    return _impl()


def platform_capabilities(provider: str) -> dict:
    from src.domains.platform.capabilities import platform_capabilities as _impl

    return _impl(provider)


def all_capabilities(providers=None) -> dict:
    from src.domains.platform.capabilities import all_capabilities as _impl

    return _impl(providers)


def user_platform_view(user_id: str) -> dict:
    from src.domains.platform.capabilities import user_platform_view as _impl

    return _impl(user_id)




def on_oauth_login(user_id: str, oauth_provider: str) -> None:
    from src.domains.platform.hooks import on_oauth_login as _impl

    return _impl(user_id, oauth_provider)


def on_oauth_unbound(user_id: str, oauth_provider: str) -> None:
    from src.domains.platform.hooks import on_oauth_unbound as _impl

    return _impl(user_id, oauth_provider)


def on_pat_saved(user_id: str, repo_provider: str) -> None:
    from src.domains.platform.hooks import on_pat_saved as _impl

    return _impl(user_id, repo_provider)


def on_pat_deleted(user_id: str, repo_provider: str) -> None:
    from src.domains.platform.hooks import on_pat_deleted as _impl

    return _impl(user_id, repo_provider)


def on_platform_disabled(user_id: str, repo_provider: str) -> None:
    from src.domains.platform.hooks import on_platform_disabled as _impl

    return _impl(user_id, repo_provider)


def is_platform_visible(provider: str) -> bool:
    from src.domains.platform.visibility import is_platform_visible as _impl

    return _impl(provider)




def platform_descriptors() -> "list[dict]":
    from src.domains.platform.registry import platform_descriptors as _impl

    return _impl()


def supported_platforms() -> "list[str]":
    from src.domains.platform.registry import supported_platforms as _impl

    return _impl()




def sync_from_admin_payload(payload: dict) -> None:
    from src.domains.platform.admin_sync import sync_from_admin_payload as _impl

    return _impl(payload)
