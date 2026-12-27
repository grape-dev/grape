from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..card import Card


@dataclass
class RenderedCard:

    payload: Any
    degraded: list[str] = field(default_factory=list)


class CardRenderer:

    def render(self, card: Card) -> RenderedCard:
        raise NotImplementedError


__all__ = ["CardRenderer", "RenderedCard"]
