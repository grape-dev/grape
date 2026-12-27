"""mgmt 进程对 ``POST /api/pipeline/handoff`` 的反向代理（Issue #6986）。

跨流水线 handoff 的权威实现在 event 进程（``webhook.pipeline_handoff_endpoint``）。
仅持有 mgmt 基址的调用方无法直达 event，这里按 nginx 同源路由把请求透传到 event
进程并回传上游状态码；代理不可达时返回带 ``available_endpoint`` 的 502 结构化信封。

上游地址解析顺序与域间总线一致（``GRAPE_EVENT_URL`` > 注册表 > 本机回退），
不在本模块硬编码端口，各部署形态的 event 端口由配置/注册表提供。
"""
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

#: 测试可替换为 httpx.MockTransport；生产为 None（默认网络栈）。
_UPSTREAM_TRANSPORT: httpx.AsyncBaseTransport | None = None


def _env_float(name: str) -> float | None:
    """从环境变量读取 float；未设/空/非法 → None（=禁用该超时）。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except (ValueError, TypeError):
        return None


_UPSTREAM_TIMEOUT = _env_float("GRAPE_HANDOFF_UPSTREAM_TIMEOUT_S")  # None = disabled
_CONNECT_TIMEOUT = _env_float("GRAPE_HANDOFF_CONNECT_TIMEOUT_S")  # None = disabled

#: 逐跳头 + 由 httpx 重算的实体头，不得透传给上游。
_DROP_REQUEST_HEADERS = {
    "host", "content-length", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
}

#: 只透传上游的实体语义头；其余（含 content-length）由响应对象重算。
_FORWARD_RESPONSE_HEADERS = ("content-type",)


def resolve_event_endpoint() -> str:
    """解析 event 进程可直达的 ``/api/pipeline/handoff`` 完整地址。"""
    base = (os.environ.get("GRAPE_EVENT_URL") or "").strip()
    if not base:
        try:
            from src.kernel.gsb.client import GsbClient
            base = GsbClient("event", caller_name="mgmt").service_base_url()
        except Exception as exc:  # noqa: BLE001 - 解析失败按不可达处理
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
    """把 mgmt 收到的 handoff 请求透传给 event 进程并回传其响应。"""
    # 服务发现可能查注册表（同步 DB），放到线程池避免阻塞事件循环。
    url = await asyncio.to_thread(resolve_event_endpoint)
    body = await request.body()
    if not url:
        return JSONResponse(
            status_code=502,
            content=build_mgmt_pipeline_handoff_unavailable(
                "", detail="event endpoint unresolved"))

    if _UPSTREAM_TIMEOUT is None and _CONNECT_TIMEOUT is None:
        timeout = None  # env 未设超时 → 不限制
    else:
        timeout = httpx.Timeout(_UPSTREAM_TIMEOUT, connect=_CONNECT_TIMEOUT)
    client = httpx.AsyncClient(transport=_UPSTREAM_TRANSPORT, timeout=timeout)
    try:
        upstream = await client.post(
            url, content=body, headers=_forward_request_headers(request))
    except Exception as exc:  # noqa: BLE001 - 传输失败一律转为可改道信封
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