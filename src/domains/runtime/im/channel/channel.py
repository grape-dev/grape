from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional
from uuid import UUID

from .capability import Capability
from .message import InboundMessage, OutboundMessage, SendResult
from .types import Scope, Type


class ChannelError(Exception):
    pass


class PermanentChannelError(ChannelError):
    pass


class ChannelRegistrationConflict(ChannelError):
    pass


class ChannelWsClosed(ChannelError):

    def __init__(self, message: str = "", close_code: Optional[int] = None) -> None:
        self.close_code = close_code
        super().__init__(message or f"ws closed code={close_code}")

    def __str__(self) -> str:
        base = super().__str__()
        if "ws closed code=" in base:
            return base
        return f"{base} (ws closed code={self.close_code})"


class CancelContext:

    def __init__(self) -> None:
        import asyncio
        self._event = asyncio.Event()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()

    async def wait(self) -> None:
        await self._event.wait()


InboundHandler = Callable[[CancelContext, InboundMessage], Awaitable[Optional[Exception]]]


@dataclass
class ChannelConfig:

    type: Type
    raw: dict[str, Any] = field(default_factory=dict)
    installation_id: UUID = UUID(int=0)
    scope: Scope = Scope.USER
    inbound_handler: Optional[InboundHandler] = None


class Channel(abc.ABC):

    @abc.abstractmethod
    def type(self) -> Type: ...

    @abc.abstractmethod
    async def connect(self, ctx: CancelContext) -> None:
        pass

    @abc.abstractmethod
    async def disconnect(self) -> None: ...

    @abc.abstractmethod
    async def send(self, out: OutboundMessage) -> SendResult: ...

    def capabilities(self) -> Capability:
        return Capability.TEXT

    def validate_config(self, raw: dict[str, Any]) -> tuple[bool, str]:
        return True, ""


ChannelFactory = Callable[[ChannelConfig], Channel]

__all__ = [
    "Channel", "ChannelConfig", "ChannelFactory", "ChannelError",
    "ChannelRegistrationConflict", "ChannelWsClosed", "PermanentChannelError",
    "CancelContext",
    "InboundHandler",
]
