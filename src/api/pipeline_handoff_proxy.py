from __future__ import annotations

import asyncio
import os

import httpx
from fastapi import Request, Response
from fastapi.responses import JSONResponse

from src.kernel.a2a_handoff_hint import (
    PIPELINE_HANDOFF_PATH,
    build_mgmt_pipeline_handoff_unavailable,
)
from src.kernel.config import log

_UPSTREAM_TRANSPORT: httpx.AsyncBaseTransport | None = None

_UPSTREAM_TIMEOUT = float(
    os.environ.get("GRAPE_HANDOFF_UPSTREAM_TIMEOUT_S", "30").strip() or 30)

_CONNECT_TIMEOUT = float(
    os.environ.get("GRAPE_HANDOFF_CONNECT_TIMEOUT_S", "5").strip() or 5)

_DROP_REQUEST_HEADERS = {
    "host", "content-length", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
}

_FORWARD_RESPONSE_HEADERS = ("content-type",)


def resolve_event_endpoint() -> str:
    base = (os.environ.get("GRAPE_EVENT_URL") or "").strip()
    if not base:
        try:
            from src.kernel.gsb.client import GsbClient
            base = GsbClient("event", caller_name="mgmt").service_base_url()
        except Exception as exc:
            log.warning("pipeline_handoff_proxy: resolve event base url failed: %s", exc)
            base = ""
    return f"{base.rstrip('/')}{PIPELINE_HANDOFF_PATH}" if base else ""


def _forward_request_headers(request: Request) -> dict[str, str]:
    return {
        k: v for k, v in request.headers.items()
        if k.lower() not in _DROP_REQUEST_HEADERS
    }


def _upstream_response_headers(upstream: httpx.Response) -> dict[str, str]:
    return {
        h: upstream.headers[h] for h in _FORWARD_RESPONSE_HEADERS
        if h in upstream.headers
    }


async def proxy_pipeline_handoff(request: Request) -> Response:
    url = await asyncio.to_thread(resolve_event_endpoint)
    body = await request.body()
    if not url:
        return JSONResponse(
            status_code=502,
            content=build_mgmt_pipeline_handoff_unavailable(
                "", detail="event endpoint unresolved"))

    timeout = httpx.Timeout(_UPSTREAM_TIMEOUT, connect=_CONNECT_TIMEOUT)
    client = httpx.AsyncClient(transport=_UPSTREAM_TRANSPORT, timeout=timeout)
    try:
        upstream = await client.post(
            url, content=body, headers=_forward_request_headers(request))
    except Exception as exc:
        log.warning(
            "pipeline_handoff_proxy: upstream %s failed: %s: %s",
            url, type(exc).__name__, exc)
        base = url.removesuffix(PIPELINE_HANDOFF_PATH)
        return JSONResponse(
            status_code=502,
            content=build_mgmt_pipeline_handoff_unavailable(
                base, detail=type(exc).__name__))
    finally:
        await client.aclose()

    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=_upstream_response_headers(upstream),
    )
