
from __future__ import annotations

from typing import Any

from src.kernel.ports._base import PortNotBound, _bind_registry

_NAME = "vcs_cards"


def bind(impl: Any, *, replace: bool = False) -> None:
    _bind_registry().bind(_NAME, impl, replace=replace)


def is_bound() -> bool:
    try:
        _bind_registry().get(_NAME)
        return True
    except PortNotBound:
        return False


def __getattr__(name: str) -> Any:
    if name.startswith("__"):
        raise AttributeError(name)
    return getattr(_bind_registry().get(_NAME), name)
