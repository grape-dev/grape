from __future__ import annotations

import os

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from src.kernel.auth_sdk import service_token as _service_token
from src.kernel.config import log

_WARNED_NO_SECRET = False

_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1")


def _client_host(request: Request) -> str:
    return (request.client.host if request.client else "") or ""


def _via_proxy(request: Request) -> bool:
    return bool(
        request.headers.get("X-Forwarded-For")
        or request.headers.get("X-Real-IP")
    )


class InternalAuthMiddleware(BaseHTTPMiddleware):

    async def dispatch(self, request: Request, call_next):
        global _WARNED_NO_SECRET
        path = request.url.path
        if not path.startswith("/internal/"):
            return await call_next(request)

        if _via_proxy(request):
            return JSONResponse(
                status_code=403,
                content={
                    "code": "INTERNAL_VIA_PROXY_FORBIDDEN",
                    "detail": "/internal/* must be reached directly, not through a proxy",
                },
            )

        is_cluster = os.environ.get("GRAPE_MODE", "").strip().lower() == "cluster"

        if not _service_token.SERVICE_SECRET:
            if is_cluster:
                if not _WARNED_NO_SECRET:
                    log.error(
                        "GRAPE_MODE=cluster but GRAPE_SERVICE_SECRET not set; "
                        "/internal/* requests rejected. Set GRAPE_SERVICE_SECRET for inter-domain auth."
                    )
                    _WARNED_NO_SECRET = True
                return JSONResponse(
                    status_code=503,
                    content={
                        "code": "SERVICE_SECRET_NOT_CONFIGURED",
                        "detail": "Cluster mode requires GRAPE_SERVICE_SECRET for /internal/* authentication",
                    },
                )
            client_host = _client_host(request)
            if client_host in _LOOPBACK_HOSTS:
                return await call_next(request)
            if not _WARNED_NO_SECRET:
                log.warning(
                    "single mode: /internal/* reached from non-loopback %s without "
                    "GRAPE_SERVICE_SECRET; rejected. Set GRAPE_SERVICE_SECRET to allow "
                    "cross-host internal calls.", client_host or "unknown",
                )
                _WARNED_NO_SECRET = True
            return JSONResponse(
                status_code=403,
                content={
                    "code": "INTERNAL_LOOPBACK_ONLY",
                    "detail": "Non-loopback /internal/* requires X-Service-Token "
                              "(set GRAPE_SERVICE_SECRET) in single mode",
                },
            )

        token = request.headers.get("X-Service-Token", "")
        source = request.headers.get("X-Service", "")
        if not _service_token.verify_service_token(token):
            return JSONResponse(
                status_code=401,
                content={"code": "SERVICE_TOKEN_INVALID", "detail": "Invalid or expired service token"},
            )
        request.state.service_caller = source
        return await call_next(request)
