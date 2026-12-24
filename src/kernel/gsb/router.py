from __future__ import annotations

import asyncio
import os
import socket
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException

from src.kernel.auth_sdk.internal_middleware import InternalAuthMiddleware
from src.kernel.config import log
from src.kernel.gsb.registry import (
    HEARTBEAT_TIMEOUT,
    deregister_service,
    discover_service,
    heartbeat_service,
    list_all_services,
    list_services,
    purge_stale,
    register_service,
)

HEARTBEAT_INTERVAL = 30

PURGE_EVERY_N_BEATS = 20

NAMESPACE_ENV = "GRAPE_GSB_NAMESPACE"


def registry_key(service_name: str, namespace: str | None = None) -> str:
    ns = (namespace if namespace is not None else os.environ.get(NAMESPACE_ENV, "")).strip()
    return f"{service_name}@{ns}" if ns else service_name

_ROLE_TO_SERVICE = {
    "mgmt": "mgmt",
    "event": "event",
    "worker": "runtime",
    "runtime": "runtime",
    "insight": "insight",
}

_ROLE_DEFAULT_PORT = {
    "mgmt": 38081,
    "event": 38082,
    "worker": 38083,
    "runtime": 38083,
    "insight": 38084,
}

_SERVICE_URL_ENV = {
    "mgmt": "GRAPE_MGMT_URL",
    "event": "GRAPE_EVENT_URL",
    "runtime": "GRAPE_RUNTIME_URL",
    "insight": "GRAPE_INSIGHT_URL",
}

_REGISTER_RETRY_BACKOFF = 15


def service_name_for_role(role: str) -> str:
    return _ROLE_TO_SERVICE.get((role or "").strip().lower(), (role or "").strip().lower())


def resolve_port(role: str, port: int | None = None) -> int:
    if port:
        return int(port)
    env_port = os.environ.get("GRAPE_GSB_PORT")
    if env_port and env_port.isdigit():
        return int(env_port)
    return _ROLE_DEFAULT_PORT.get((role or "").strip().lower(), 38080)


def resolve_base_url(service_name: str, port: int, base_url: str | None = None) -> str:
    if base_url:
        return base_url.rstrip("/")
    env_any = os.environ.get("GRAPE_GSB_BASE_URL")
    if env_any:
        return env_any.rstrip("/")
    env_key = _SERVICE_URL_ENV.get(service_name)
    if env_key:
        env_url = os.environ.get(env_key)
        if env_url:
            return env_url.rstrip("/")
    return f"http://127.0.0.1:{port}"


def _has_internal_auth_middleware(app: FastAPI) -> bool:
    for m in getattr(app, "user_middleware", []) or []:
        if getattr(m, "cls", None) is InternalAuthMiddleware:
            return True
    return False


class GsbService:

    def __init__(
        self,
        name: str,
        port: int,
        app: FastAPI,
        base_url: str | None = None,
        health_url: str = "/api/ping",
        version: str | None = None,
    ):
        self.name = name
        self.namespace = os.environ.get(NAMESPACE_ENV, "").strip()
        self.key = registry_key(name, self.namespace)
        self.port = port
        self.app = app
        self.base_url = resolve_base_url(name, port, base_url)
        self.health_url = health_url
        self.version = version or str(getattr(app, "version", "1") or "1")
        self.started_at = time.time()

        self.internal_router = APIRouter(prefix="/internal")
        self._mounted = False
        self._registered = False
        self._heartbeat_task: asyncio.Task | None = None
        self._last_register_error = 0.0
        self._stopping = False
        self._build_routes()


    def _build_routes(self) -> None:
        router = self.internal_router

        @router.get("/gsb/services")
        async def gsb_list_services(include_offline: bool = True) -> dict:
            rows = list_all_services(include_offline=include_offline)
            return {
                "count": len(rows),
                "online": sum(1 for r in rows if r.get("alive")),
                "heartbeat_timeout": HEARTBEAT_TIMEOUT,
                "now": time.time(),
                "services": rows,
            }

        @router.get("/gsb/services/{name}")
        async def gsb_discover(name: str) -> dict:
            svc = discover_service(name)
            if not svc:
                raise HTTPException(status_code=404, detail=f"service not registered or stale: {name}")
            return svc


    def mount(self) -> None:
        if self._mounted:
            return
        self._mounted = True

        if os.environ.get("GRAPE_MODE", "").strip().lower() == "cluster" and not _has_internal_auth_middleware(self.app):
            self.app.add_middleware(InternalAuthMiddleware)

        self.app.include_router(self.internal_router)
        log.info(f"GSB routes mounted: /internal/gsb/services (service={self.key})")

    def _metadata(self) -> dict[str, Any]:
        return {
            "role": self.name,
            "namespace": self.namespace or socket.gethostname(),
            "port": self.port,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "version": self.version,
            "started_at": datetime.fromtimestamp(self.started_at, tz=timezone.utc).isoformat(),
        }

    def register(self) -> bool:
        try:
            register_service(
                name=self.key,
                base_url=self.base_url,
                health_url=self.health_url,
                metadata=self._metadata(),
                version=self.version,
            )
            self._registered = True
            log.info(
                f"GSB registered: service={self.key} base_url={self.base_url} "
                f"health={self.health_url} version={self.version}"
            )
            return True
        except Exception as e:
            self._registered = False
            self._last_register_error = time.time()
            log.warning(f"GSB register failed: service={self.key} err={type(e).__name__}: {e}")
            return False

    async def startup(self) -> None:
        self._stopping = False
        self.register()
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def shutdown(self) -> None:
        self._stopping = True
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._heartbeat_task = None
        try:
            deregister_service(self.key)
            log.info(f"GSB deregistered: service={self.key}")
        except Exception as e:
            log.warning(f"GSB deregister failed: service={self.key} err={type(e).__name__}: {e}")

    async def _heartbeat_loop(self) -> None:
        beats = 0
        while not self._stopping:
            try:
                if not self._registered:
                    self.register()
                else:
                    heartbeat_service(self.key)
                    self._registered = True
            except Exception as e:
                self._registered = False
                now = time.time()
                if now - self._last_register_error > _REGISTER_RETRY_BACKOFF:
                    self._last_register_error = now
                    log.warning(f"GSB heartbeat failed: service={self.key} err={type(e).__name__}: {e}")

            beats += 1
            if beats % PURGE_EVERY_N_BEATS == 0:
                try:
                    purged = purge_stale()
                    if purged:
                        log.info(f"GSB purge_stale: {purged} stale service(s) marked offline")
                except Exception as e:
                    log.warning(f"GSB purge_stale failed: {type(e).__name__}: {e}")

            try:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
            except asyncio.CancelledError:
                break


def init_gsb(app: FastAPI, role: str, port: int | None = None, base_url: str | None = None) -> GsbService:
    name = service_name_for_role(role)
    resolved_port = resolve_port(role, port)
    svc = GsbService(name=name, port=resolved_port, app=app, base_url=base_url)
    svc.mount()
    app.state.gsb = svc
    return svc


def get_gsb(app: FastAPI) -> GsbService | None:
    return getattr(app.state, "gsb", None)


__all__ = [
    "HEARTBEAT_INTERVAL",
    "NAMESPACE_ENV",
    "registry_key",
    "GsbService",
    "get_gsb",
    "init_gsb",
    "resolve_base_url",
    "resolve_port",
    "service_name_for_role",
    "list_services",
]
