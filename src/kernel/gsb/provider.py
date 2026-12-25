from __future__ import annotations

import contextlib
import os
import threading
from typing import Any, Callable

from src.kernel.config import log
from src.kernel.gsb import route_config
from src.kernel.gsb.client import (
    GsbRemoteChannelError,
    GsbRemoteTimeoutError,
    GsbRemoteUnreachableError,
)
from src.kernel.ports import pipeline as _pipeline

_PROVIDERS: dict[str, dict[str, Callable[[], Any] | None]] = {}

_MODE_LIB = "lib"
_MODE_REMOTE = "remote"

_REMOTE_CHANNEL_ERRORS: tuple = ()
try:
    import httpx as _httpx

    _REMOTE_CHANNEL_ERRORS = (_httpx.TransportError,)
except ImportError:
    _httpx = None


def register_provider(
    name: str,
    local_cls: Callable[[], Any],
    remote_cls: Callable[[], Any] | None = None,
) -> None:
    _PROVIDERS[name] = {"local": local_cls, "remote": remote_cls}
    _ROUTED_SERVICE_CACHE.drop(name)


def _ensure_registered() -> None:
    if not _PROVIDERS:
        _pipeline.ensure_providers_registered()



_ROLE_DOMAIN = {
    "server": "mgmt",
    "mgmt": "mgmt",
    "event": "runtime",
    "worker": "runtime",
    "runtime": "runtime",
    "insight": "insight",
}


def caller_domain() -> str | None:
    for key in ("GRAPE_PROCESS_ROLE", "GRAPE_SERVICE_NAME"):
        raw = (os.environ.get(key) or "").strip().lower()
        if raw in _ROLE_DOMAIN:
            return _ROLE_DOMAIN[raw]
    try:
        from src.kernel import db_registry

        return db_registry.current_domain()
    except Exception as exc:
        log.warning(f"caller_domain fallback failed: {type(exc).__name__}: {exc}")
        return None


def matrix_forces_lib(target_service: str) -> bool:
    return target_service == "mgmt"




def decide_mode(service: str, method: str) -> str:
    if matrix_forces_lib(service):
        return _MODE_LIB
    if not is_remote_mode():
        return _MODE_LIB
    key = f"{service}.{method}"
    row = route_config.get_cached_route(key)
    if row:
        value = (row.get("mode") or "").strip().lower()
        if value in (_MODE_LIB, _MODE_REMOTE):
            return value
    if key in _BUILTIN_LIB_KEYS:
        return _MODE_LIB
    if method in route_config.PUBLIC_PRIMITIVES.get(service, ()):
        return _MODE_LIB
    return _MODE_REMOTE


_BUILTIN_LIB_KEYS = frozenset({
    "mgmt.verify_session_token",
    "insight.log_obs",
    "insight.log_api_latency",
    "insight.log_llm_usage",
    "mgmt.get_repo_webhook_config",
    "mgmt.get_agent_session",
    "mgmt.get_scene_config",
    "mgmt.get_scene_pool_engine_ids",
    "mgmt.get_bot_config",
    "mgmt.get_skill",
    "runtime.get_events",
    "runtime.get_event_detail",
    "runtime.get_tasks",
    "runtime.get_task_messages",
    "runtime.get_runtimes",
    "runtime.get_chat_messages",
    "insight.query_alerts",
    "insight.aggregate_runtime_stats",
})


def is_remote_mode() -> bool:
    return os.environ.get("GRAPE_PROVIDER_MODE", "").strip().lower() == "remote"


def _require_local(name: str, entry: dict) -> Any:
    local_factory = entry["local"]
    if local_factory is None:
        raise ValueError(f"Local provider not registered for service: {name}")
    return local_factory()




class _RoutedService:

    def __init__(self, name: str, entry: dict):
        self._svc_name = name
        self._local_factory = entry["local"]
        self._remote_factory = entry["remote"]
        self._lock = threading.Lock()
        self._local: Any = None
        self._remote: Any = None

    @property
    def service_name(self) -> str:
        return self._svc_name

    def _instance(self, mode: str) -> Any:
        if mode == _MODE_REMOTE:
            if self._remote is None:
                self._remote = self._remote_factory()
            return self._remote
        if self._local is None:
            self._local = self._local_factory()
        return self._local

    def _remote_timeout_ctx(self, method: str):
        try:
            ms = route_config.get_cached_timeout_ms(f"{self._svc_name}.{method}")
            if not ms or ms <= 0:
                return contextlib.nullcontext()
            remote_http = getattr(self._remote, "client", None)
            with_timeout = getattr(remote_http, "with_timeout", None)
            if callable(with_timeout):
                return with_timeout(ms / 1000.0)
            return contextlib.nullcontext()
        except Exception as exc:
            log.debug(f"per-method remote timeout not applied "
                      f"({self._svc_name}.{method}): {exc}")
            return contextlib.nullcontext()

    def __getattr__(self, method: str):
        if method.startswith("_"):
            raise AttributeError(method)
        target = getattr(self._instance(_MODE_LIB), method, None)
        if not callable(target):
            raise AttributeError(f"{self._svc_name}.{method}")

        def _dispatch(*args: Any, **kwargs: Any) -> Any:
            mode = decide_mode(self._svc_name, method)

            def _call() -> Any:
                impl = getattr(self._instance(mode), method)
                if mode != _MODE_REMOTE:
                    return impl(*args, **kwargs)
                with self._remote_timeout_ctx(method):
                    try:
                        return impl(*args, **kwargs)
                    except _REMOTE_CHANNEL_ERRORS as exc:
                        if _httpx is not None and isinstance(exc, _httpx.TimeoutException):
                            raise GsbRemoteTimeoutError(
                                f"GSB remote timeout: {self._svc_name}.{method} "
                                f"({type(exc).__name__})"
                            ) from exc
                        raise GsbRemoteUnreachableError(
                            f"GSB remote unreachable: {self._svc_name}.{method} "
                            f"({type(exc).__name__})"
                        ) from exc

            try:
                from src.kernel.otel import feature_span as _feature_span
            except Exception:
                return _call()
            with _feature_span(f"gsb {self._svc_name}.{method}", {
                "gsb.service": self._svc_name,
                "gsb.method": method,
                "gsb.mode": mode,
                "gsb.caller": caller_domain() or "",
            }):
                return _call()

        return _dispatch




def get_local_service(name: str) -> Any:
    _ensure_registered()
    entry = _PROVIDERS.get(name)
    if not entry or entry["local"] is None:
        raise ValueError(f"Local provider not registered for service: {name}")
    return entry["local"]()




class _RoutedServiceCache:

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[dict, Any]] = {}

    def get(self, name: str, entry: dict) -> Any:
        with self._lock:
            cached = self._items.get(name)
            if cached is not None and cached[0] is entry:
                return cached[1]
            proxy = _RoutedService(name, entry)
            self._items[name] = (entry, proxy)
            return proxy

    def drop(self, name: str) -> None:
        with self._lock:
            self._items.pop(name, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_ROUTED_SERVICE_CACHE = _RoutedServiceCache()


def get_service(name: str) -> Any:
    _ensure_registered()
    if name not in _PROVIDERS:
        raise ValueError(
            f"Unknown service: {name}. "
            f"Did you register_provider('{name}', ...)?"
        )
    entry = _PROVIDERS[name]
    if matrix_forces_lib(name) or not is_remote_mode() or entry["remote"] is None:
        return _require_local(name, entry)
    return _ROUTED_SERVICE_CACHE.get(name, entry)


__all__ = [
    "register_provider",
    "get_service",
    "get_local_service",
    "get_mgmt_service",
    "get_runtime_service",
    "get_insight_service",
    "is_remote_mode",
    "decide_mode",
    "caller_domain",
    "matrix_forces_lib",
    "GsbRemoteChannelError",
    "GsbRemoteTimeoutError",
    "GsbRemoteUnreachableError",
]




def get_mgmt_service() -> Any:
    return get_service("mgmt")


def get_runtime_service() -> Any:
    return get_service("runtime")


def get_insight_service() -> Any:
    return get_service("insight")
