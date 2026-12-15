from __future__ import annotations

from typing import Optional

from .channel import Channel, ChannelConfig, ChannelFactory
from .types import Type


class ChannelRegistry:
    def __init__(self) -> None:
        self._factories: dict[Type, ChannelFactory] = {}

    def register(self, t: Type, factory: ChannelFactory) -> None:
        self._factories[t] = factory

    def unregister(self, t: Type) -> None:
        self._factories.pop(t, None)

    def build(self, cfg: ChannelConfig) -> Optional[Channel]:
        factory = self._factories.get(cfg.type)
        if factory is None:
            return None
        return factory(cfg)

    def registered(self) -> tuple[Type, ...]:
        return tuple(self._factories)


_default = ChannelRegistry()


def default_registry() -> ChannelRegistry:
    return _default


__all__ = ["ChannelRegistry", "default_registry"]
