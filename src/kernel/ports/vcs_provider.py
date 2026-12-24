
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from src.kernel.ports._base import PortNotBound, _bind_registry

_NAME = "vcs_provider"


@runtime_checkable
class VCSProviderPort(Protocol):

    def verify_token(self, token: str) -> dict: ...
    def get_user_login(self, token: str) -> str: ...
    def token_expiry(self, token: str) -> dict: ...
    def fetch_user_token(self, username: str, user_id: str) -> str: ...
    def resolve_repo_token(self, repo_key: str) -> str: ...
    def token_storage_field(self) -> str: ...
    def webhook_token_field(self) -> str: ...
    def session_token_field(self) -> str: ...
    def global_bot_meta_key(self) -> str: ...
    def global_bot_status_meta_key(self) -> str: ...
    def pat_create_url(self) -> str: ...


def bind(impl: Any, *, replace: bool = False) -> None:
    _bind_registry().bind(_NAME, impl, replace=replace)


def is_bound() -> bool:
    try:
        _bind_registry().get(_NAME)
        return True
    except PortNotBound:
        return False


def create_provider(provider: str) -> VCSProviderPort:
    return _bind_registry().get(_NAME).create_provider(provider)


def create_provider_from_repo_key(repo_key: str) -> VCSProviderPort:
    return _bind_registry().get(_NAME).create_provider_from_repo_key(repo_key)


__all__ = ["VCSProviderPort", "PortNotBound", "bind", "is_bound",
           "create_provider", "create_provider_from_repo_key"]
