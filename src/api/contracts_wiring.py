
from __future__ import annotations

import logging
from typing import Any, Callable, Sequence

from src.kernel.ports import (
    accounts,
    engines,
    plugins,
    im,
    oauth,
    pipeline,
    repos,
    tokens,
    vcs_cards,
    vcs_provider,
)

log = logging.getLogger(__name__)


class _Aggregate:

    __slots__ = ("_loaders", "_names", "_cache")

    def __init__(self, loaders: Sequence[tuple[str, Callable[[], Any]]]) -> None:
        self._loaders = list(loaders)
        self._names = [n for n, _ in loaders]
        self._cache: dict[str, Any] = {}

    def _module(self, label: str) -> Any:
        mod = self._cache.get(label)
        if mod is None:
            loader = dict(self._loaders)[label]
            mod = loader()
            self._cache[label] = mod
        return mod

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        for label in self._names:
            try:
                mod = self._module(label)
            except Exception as exc:
                log.warning("port candidate %s failed to load: %s", label, exc)
                continue
            try:
                return getattr(mod, name)
            except AttributeError:
                continue
        raise AttributeError(
            f"{name!r} not found in any port candidate: {', '.join(self._names)}"
        )

    def __dir__(self) -> list[str]:
        names: set[str] = set()
        for label in self._names:
            try:
                names.update(dir(self._module(label)))
            except Exception:
                continue
        return sorted(names)


def _lazy(dotted: str) -> Callable[[], Any]:
    def _load() -> Any:
        import importlib

        return importlib.import_module(dotted)

    _load.__name__ = f"load_{dotted.replace('.', '_')}"
    return _load


PORT_TARGETS: dict[str, tuple[str, ...]] = {
    "tokens": (
        "src.domains.mgmt.user.db",
        "src.domains.mgmt.auth.credential_crypto",
        "src.domains.mgmt.auth.grape_account_db",
        "src.domains.runtime.public",
        "src.domains.mgmt.public",
        # Issue #6605：rc 契约列探测原语（repo_credential_schema_ready）只在
        # insight public（rc 表 owner 域）；排末位，前面候选先命中、既有符号解析不变。
        "src.domains.insight.public",
    ),
    "repos": (
        "src.domains.mgmt.user.repo_manager",
        "src.domains.mgmt.public",
        "src.domains.mgmt.user.db",
        "src.domains.runtime.public",
    ),
    "accounts": (
        "src.domains.mgmt.auth.grape_account_db",
        "src.kernel.security_config",
        "src.domains.mgmt.auth",
        "src.domains.mgmt.public",
    ),
    "oauth": (
        "src.domains.mgmt.auth.providers",
        "src.domains.mgmt.public",
    ),
    "vcs_provider": (
        "src.domains.mgmt.vcs",
    ),
    "vcs_cards": (
        "src.domains.runtime.vcs.platform_card",
        "src.domains.runtime.vcs.providers",
        "src.domains.runtime.vcs.token_error",
        "src.domains.runtime.public",
    ),
    "engines": (
        "src.domains.runtime.engine.engine_select",
        "src.domains.runtime.engine.instances",
        "src.domains.runtime.engine.service",
        "src.domains.runtime.public",
        "src.domains.mgmt.user.db",
    ),
    "plugins": (
        "src.domains.runtime.engine.plugin_state",
    ),
    "im": (
        "src.domains.runtime.im.feishu_async",
        "src.domains.runtime.public",
    ),
    "pipeline": (
        "src.domains.runtime.pipeline.event_pipeline",
        "src.domains.runtime.engine.repogit",
        "src.domains.runtime.public",
        "src.domains.mgmt.public",
        "src.domains.contracts",
    ),
}

_PORTS = {
    "tokens": tokens,
    "repos": repos,
    "accounts": accounts,
    "oauth": oauth,
    "vcs_provider": vcs_provider,
    "vcs_cards": vcs_cards,
    "engines": engines,
    "im": im,
    "pipeline": pipeline,
    "plugins": plugins,
}


def bind_all(*, replace: bool = True) -> list[str]:
    bound: list[str] = []
    for name, port in _PORTS.items():
        targets = PORT_TARGETS[name]
        agg = _Aggregate([(t, _lazy(t)) for t in targets])
        port.bind(agg, replace=replace)
        bound.append(name)
    try:
        from src.kernel.service_lifecycle import boot_id
        _boot = boot_id()
    except Exception:
        _boot = "-"
    log.info("kernel ports bound: %s boot_id=%s", ", ".join(bound), _boot)
    return bound


def ensure_bound() -> None:
    for name, port in _PORTS.items():
        if not port.is_bound():
            bind_all(replace=True)
            return