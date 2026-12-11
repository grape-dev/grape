from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol

from ..channel.message import InboundMessage, Source
from ..channel.types import Scope


@dataclass
class SessionBinding:
    installation_id: str
    binding_key: str
    chat_type: str = "p2p"
    scope: Scope = Scope.USER
    repo_key: str = ""
    agent_type: str = "chat"
    runtime_session_id: str = ""
    config: dict = field(default_factory=dict)


def binding_key(source: Source) -> str:
    if source.thread_root:
        return f"{source.chat_id}#{source.thread_root}"
    return source.chat_id


class BindingStore(Protocol):
    def get(self, installation_id: str, key: str) -> Optional[SessionBinding]: ...
    def upsert(self, binding: SessionBinding) -> SessionBinding: ...


class InMemoryBindingStore:

    def __init__(self, fail_next_get: bool = False) -> None:
        self._rows: dict[tuple, SessionBinding] = {}
        self.fail_next_get = fail_next_get

    def get(self, installation_id: str, key: str) -> Optional[SessionBinding]:
        if self.fail_next_get:
            self.fail_next_get = False
            raise RuntimeError("db locked")
        return self._rows.get((installation_id, key))

    def upsert(self, binding: SessionBinding) -> SessionBinding:
        self._rows[(binding.installation_id, binding.binding_key)] = binding
        return binding


@dataclass
class RouteDecision:

    repo_key: str
    agent_type: str


def resolve_route(installation, binding: Optional[SessionBinding],
                  explicit_agent: str = "") -> RouteDecision:
    repo_key = binding.repo_key if binding else ""
    if explicit_agent:
        return RouteDecision(repo_key, explicit_agent)
    if binding and binding.agent_type:
        return RouteDecision(repo_key, binding.agent_type)
    if installation.scope == Scope.REPO:
        return RouteDecision(installation.repo_key, "vod")
    return RouteDecision("", "chat")


__all__ = [
    "SessionBinding", "binding_key", "BindingStore", "InMemoryBindingStore",
    "RouteDecision", "resolve_route",
]
