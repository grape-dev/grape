"""Issue #6438：pipeline handoff 服务端路由与跨场景交办一致性。

覆盖 Spec 的三条验收路径：
1. event 进程部署下 ``POST /api/pipeline/handoff`` 不再裸 405：event app 真实挂载该
   POST，且入口把 ``target_scene_id`` / ``target_node`` / ``carried_context`` 原样交给
   a2a handoff（与 ``POST /api/a2a`` 等价，不丢跨场景上下文）；
2. mgmt 命中时返回结构化、可直接改道的 a2a 指引：405 保留语义，但带字段名
   （target_scene_id/target_node）、可复制样例（含 carried_context）与替代入口；
3. mgmt live /openapi.json 与静态落盘契约对齐：``pipeline_handoff`` 命令不再只存在于
   静态契约、live 契约缺失（否则 CLI ``grape refresh`` 拿不到该命令）。
"""
import asyncio
import json
import os
import subprocess
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6438_pipeline_handoff.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database
from src.domains.runtime.routes import webhook
from src.domains.runtime.routes.webhook import (
    A2AHandoffBody,
    pipeline_handoff_endpoint,
)

init_database()

_EVENT_ROUTES_TPL = (
    "import json,sys;"
    "from importlib import import_module;"
    "from src.api.openapi import _registered_pairs;"
    "m=import_module(sys.argv[1]);"
    "print(json.dumps(sorted(_registered_pairs(m.app))))"
)


def _event_route_pairs():
    """event 进程真实路由表（子进程装配，避免与 mgmt app 同进程串味角色/库）。"""
    proc = subprocess.run(
        [sys.executable, "-c", _EVENT_ROUTES_TPL, "src.api.grape_event_server"],
        cwd=ROOT, capture_output=True, timeout=120, check=False,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    assert proc.returncode == 0, (
        "event 进程装配失败，无法断言挂载面（fail-closed）："
        + (proc.stderr or b"").decode(errors="replace")[-800:])
    return {(str(p), str(m).upper()) for p, m in json.loads(proc.stdout or "[]")}


# ─────────────── 路径 1：event 进程承载 + 等价 a2a handoff ───────────────

def test_event_process_mounts_pipeline_handoff_post():
    """event 进程必须真实挂载 POST /api/pipeline/handoff（权威承载侧）。"""
    assert ("/api/pipeline/handoff", "POST") in _event_route_pairs()


def test_event_pipeline_handoff_forwards_target_fields_and_carried_context(monkeypatch):
    """pipeline handoff 与 a2a 等价：目标场景/节点/携带上下文原样透传，不改写。"""
    seen = {}

    async def fake_a2a(request, body, user):
        seen["body"] = body
        return {"status": "ok", "seq": 11, "agent": body.agent}

    monkeypatch.setattr(webhook, "a2a_endpoint", fake_a2a)

    body = A2AHandoffBody(agent="coding", payload={
        "repository": "o/r", "issue_number": "1",
        "target_scene_id": "custom-6438", "target_node": "coding",
        "carried_context": {"spec_ref": "spec-6438", "rating": "ready"},
    })
    out = asyncio.run(pipeline_handoff_endpoint(None, body, None))

    assert out == {"status": "ok", "seq": 11, "agent": "coding"}
    payload = seen["body"].payload
    assert payload["target_scene_id"] == "custom-6438"
    assert payload["target_node"] == "coding"
    assert payload["carried_context"] == {"spec_ref": "spec-6438", "rating": "ready"}


# ─────────────── 路径 2：mgmt 命中改为反代 event；失败给出可改道端点 ───────────────

def test_mgmt_pipeline_handoff_reverse_proxies_to_event():
    """Issue #6986：mgmt 路由不再返回 405，而是反代 event 并回传上游结果。"""
    import httpx
    from src.api import pipeline_handoff_proxy as proxy

    captured = {}

    def _upstream(request):
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"status": "ok", "seq": 9})

    proxy._UPSTREAM_TRANSPORT = httpx.MockTransport(_upstream)
    try:
        from src.api import grape_server
        handler = next(
            r.endpoint for r in grape_server.app.routes
            if getattr(r, "path", "") == "/api/pipeline/handoff"
            and "POST" in (getattr(r, "methods", set()) or set()))
        scope = {
            "type": "http", "method": "POST", "path": "/api/pipeline/handoff",
            "headers": [(b"authorization", b"Bearer tk_x"),
                        (b"content-type", b"application/json")],
            "query_string": b"",
        }

        async def _receive():
            return {"type": "http.request", "body": b'{"agent":"coding"}',
                    "more_body": False}

        from starlette.requests import Request
        resp = asyncio.run(handler(Request(scope, _receive)))
        assert resp.status_code == 200
        assert json.loads(resp.body) == {"status": "ok", "seq": 9}
        assert captured["url"].endswith("/api/pipeline/handoff")
        assert captured["auth"] == "Bearer tk_x"
    finally:
        proxy._UPSTREAM_TRANSPORT = None


# ─────────────── 路径 3：mgmt live 契约与静态契约对齐 ───────────────

def test_mgmt_live_contract_exposes_pipeline_handoff():
    """live /openapi.json 必须含 pipeline_handoff —— 否则 CLI 刷新后命令缺失。"""
    from src.api import grape_server

    schema = grape_server.app.openapi()
    op = (schema.get("paths") or {}).get("/api/pipeline/handoff", {}).get("post")
    assert op is not None
    assert op["operationId"] == "pipeline_handoff"
    assert {"apiKey": []} in op["security"]