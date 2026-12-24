
from __future__ import annotations

import threading
from typing import Any, Protocol, runtime_checkable


class PortNotBound(RuntimeError):

    def __init__(self, name: str, hint: str = "") -> None:
        msg = (
            f"kernel port {name!r} is not bound. The assembly layer "
            f"(src/api/contracts_wiring.py) must bind it during startup."
        )
        if hint:
            msg = f"{msg} {hint}"
        super().__init__(msg)
        self.name = name


@runtime_checkable
class Port(Protocol):

    def __port_name__(self) -> str:
        ...


_POST_BIND_HOOKS: list[Any] = []


def on_bind(hook: Any) -> None:
    _POST_BIND_HOOKS.append(hook)


class _Registry:

    __slots__ = ("_bindings", "_lock")

    def __init__(self) -> None:
        self._bindings: dict[str, Any] = {}
        self._lock = threading.Lock()

    def bind(self, name: str, impl: Any, *, replace: bool = False) -> None:
        with self._lock:
            if name in self._bindings and not replace:
                raise RuntimeError(
                    f"kernel port {name!r} bound twice; pass replace=True if a test "
                    f"is rebinding it deliberately"
                )
            self._bindings[name] = impl
        for hook in tuple(_POST_BIND_HOOKS):
            hook(name)

    def get(self, name: str) -> Any:
        impl = self._bindings.get(name)
        if impl is None:
            raise PortNotBound(name)
        return impl

    def clear(self) -> None:
        with self._lock:
            self._bindings.clear()

    def bound_names(self) -> list[str]:
        return sorted(self._bindings)


_REGISTRY = _Registry()


def get_binding(name: str) -> Any:
    return _REGISTRY.get(name)


def clear_bindings() -> None:
    _REGISTRY.clear()


def bound_names() -> list[str]:
    return _REGISTRY.bound_names()


def _bind_registry() -> _Registry:
    return _REGISTRY
