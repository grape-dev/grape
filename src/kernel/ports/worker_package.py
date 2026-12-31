from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from src.kernel.ports._base import PortNotBound, _bind_registry

_NAME = "worker_package"


@runtime_checkable
class WorkerPackagePort(Protocol):

    def is_obs_source(self) -> bool: ...

    def published_version_or_code(self, fallback_version: Any, normalize: Any) -> str: ...


def bind(impl: Any, *, replace: bool = False) -> None:
    _bind_registry().bind(_NAME, impl, replace=replace)


def is_bound() -> bool:
    try:
        _bind_registry().get(_NAME)
        return True
    except PortNotBound:
        return False


def is_obs_source() -> bool:
    return _bind_registry().get(_NAME).is_obs_source()


def published_version_or_code(fallback_version: Any, normalize: Any) -> str:
    return _bind_registry().get(_NAME).published_version_or_code(fallback_version, normalize)


__all__ = ["WorkerPackagePort", "bind", "is_bound", "is_obs_source",
           "published_version_or_code"]