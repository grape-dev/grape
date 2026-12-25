from __future__ import annotations

import functools
import importlib
import logging
import os
import pkgutil
from typing import Callable, Mapping

log = logging.getLogger("sandbox-backends")


@functools.lru_cache(maxsize=1)
def _build_registries() -> tuple[dict, dict, dict, dict]:
    cloud_registry: dict[str, type] = {}
    local_registry: dict[str, type] = {}
    adapter_registry: dict[str, object] = {}
    full_adapter_registry: dict[str, object] = {}

    for mod_info in pkgutil.iter_modules(__path__):
        if mod_info.name.startswith("_") or mod_info.name == "api":
            continue
        try:
            mod = importlib.import_module(f"{__name__}.{mod_info.name}")
        except (ModuleNotFoundError, ImportError) as e:
            log.warning(f"backend module '{mod_info.name}' import failed: {e}")
            continue

        adapter = getattr(mod, "ADAPTER", None)
        provider = getattr(mod, "PROVIDER", None)
        if not adapter or not provider:
            continue

        if adapter.platform != mod_info.name:
            log.error(
                f"platform mismatch: module={mod_info.name}, "
                f"adapter.platform={adapter.platform}, skipping"
            )
            continue

        if getattr(adapter, "is_cloud", True):
            cloud_registry[adapter.platform] = provider
        else:
            local_registry[adapter.platform] = provider
        adapter_registry[adapter.platform] = adapter
        full_adapter_registry[adapter.platform] = adapter

    disabled = os.environ.get("GRAPESANDBOX_DISABLED_PLATFORMS", "")
    _disabled = {p.strip() for p in disabled.split(",") if p.strip()}
    if _disabled:
        for _p in _disabled:
            if _p in cloud_registry:
                log.info(f"sandbox platform '{_p}' disabled (GRAPESANDBOX_DISABLED_PLATFORMS), hidden from registry")
                cloud_registry.pop(_p, None)
                adapter_registry.pop(_p, None)

    return cloud_registry, local_registry, adapter_registry, full_adapter_registry


def get_cloud_registry() -> dict[str, type]:
    return _build_registries()[0]


def get_local_registry() -> dict[str, type]:
    return _build_registries()[1]


def get_adapter(platform: str):
    return _build_registries()[2].get(platform)


def get_adapter_unfiltered(platform: str):
    return _build_registries()[3].get(platform)


def get_all_adapters() -> list:
    return list(_build_registries()[2].values())


def get_supported_platforms() -> list[str]:
    return sorted(_build_registries()[2].keys())


def get_cloud_platforms() -> list[str]:
    return sorted(_build_registries()[0].keys())


def get_default_cloud_platform() -> str | None:
    cloud = _build_registries()[0]
    adapters = _build_registries()[2]
    if not cloud:
        return None
    return min(cloud.keys(), key=lambda p: getattr(adapters[p], "priority", 100))


def default_registry() -> Mapping[str, Callable]:
    _, _, adapter_registry, _full = _build_registries()
    return {platform: functools.partial(adapter.build_provider)
            for platform, adapter in adapter_registry.items()}


def reload_registries() -> None:
    _build_registries.cache_clear()
