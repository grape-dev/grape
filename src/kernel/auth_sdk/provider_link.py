import threading
from typing import Any, Callable

from src.kernel.ports import oauth as _oauth
from src.kernel.ports import vcs_cards as _vcs_cards

_refresh_registry: "dict[str, Callable[[int], 'str | None']]" = {}
_registry_guard = threading.Lock()


def register_refresh_implementation(provider: str, refresh_fn) -> None:
    with _registry_guard:
        _refresh_registry[provider] = refresh_fn


def _refresh_capability(provider: str) -> bool:
    with _registry_guard:
        return provider in _refresh_registry


def oauth_fill_targets() -> "list[dict]":
    try:
        channels = set(_oauth.list_providers() or [])
    except Exception:
        channels = set()
    try:
        platforms = set(_vcs_cards.list_vcs_platforms() or [])
    except Exception:
        platforms = set()
    return [
        {"provider": p, "supports_refresh": _refresh_capability(p)}
        for p in sorted(channels & platforms)
    ]


def refresh_token_for(user_id: str, provider: str) -> "str | None":
    if not provider:
        return None
    with _registry_guard:
        fn = _refresh_registry.get(provider)
    if fn is None:
        return None
    try:
        return fn(user_id)
    except Exception:
        return None
