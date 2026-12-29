"""Issue #6986：mgmt 对 POST /api/pipeline/handoff 的反向代理。

两条验收路径：
1. 代理成功：请求体/Authorization 原样透传 event，回传上游状态码与响应体；
2. 代理失败：返回 502 结构化信封，含 available_endpoint/retry_hint/reason，
   调用方可据此改道到 event 侧端点。
"""
import asyncio
import json
import os

import httpx

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6986_proxy.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from starlette.requests import Request

from src.api import pipeline_handoff_proxy as proxy


def _request(body: bytes = b'{"agent":"coding","payload":{}}') -> Request:
    scope = {
        "type": "http", "method": "POST", "path": "/api/pipeline/handoff",
        "headers": [(b"authorization", b"Bearer tk_test"),
                    (b"content-type", b"application/json")],
        "query_string": b"",
    }

    async def _receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, _receive)


def test_proxy_forwards_body_and_auth_and_relays_upstream(monkeypatch):
    monkeypatch.setenv("GRAPE_EVENT_URL", "http://event.test:38081")
    seen = {}

    def _upstream(request):
        seen["url"] = str(request.url)
        seen["body"] = request.content
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(400, json={"detail": {"error_code": "A2A_X"}})

    monkeypatch.setattr(proxy, "_UPSTREAM_TRANSPORT", httpx.MockTransport(_upstream))
    resp = asyncio.run(proxy.proxy_pipeline_handoff(_request()))

    assert resp.status_code == 400
    assert json.loads(resp.body) == {"detail": {"error_code": "A2A_X"}}
    assert seen["url"] == "http://event.test:38081/api/pipeline/handoff"
    assert seen["body"] == b'{"agent":"coding","payload":{}}'
    assert seen["auth"] == "Bearer tk_test"


def test_proxy_failure_returns_structured_reroute_envelope(monkeypatch):
    monkeypatch.setenv("GRAPE_EVENT_URL", "http://event.test:38081")

    def _upstream(request):
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(proxy, "_UPSTREAM_TRANSPORT", httpx.MockTransport(_upstream))
    resp = asyncio.run(proxy.proxy_pipeline_handoff(_request()))

    assert resp.status_code == 502
    body = json.loads(resp.body)
    assert body["error_code"] == "A2A_PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE"
    assert body["available_endpoint"] == "http://event.test:38081/api/pipeline/handoff"
    assert body["retry_hint"]["action"] == "retry_available_endpoint"
    assert body["retry_hint"]["url"] == body["available_endpoint"]
    assert body["reason"] == "event_upstream_unavailable"


def test_proxy_unresolved_endpoint_gives_guidance_not_relative_url(monkeypatch):
    """event 基址解析不出时不把相对路径当可用端点，改给不可解析原因与指引。"""
    monkeypatch.setenv("GRAPE_EVENT_URL", "")
    monkeypatch.setattr(proxy, "resolve_event_endpoint", lambda: "")
    resp = asyncio.run(proxy.proxy_pipeline_handoff(_request()))

    assert resp.status_code == 502
    body = json.loads(resp.body)
    assert body["available_endpoint"] is None
    assert body["reason"] == "event_endpoint_unresolved"
    assert body["retry_hint"]["action"] == "resolve_event_endpoint"
    assert "GRAPE_EVENT_URL" in body["retry_hint"]["guidance"]
    assert body["retry_hint"].get("url") is None