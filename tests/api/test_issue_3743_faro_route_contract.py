"""Issue #3743：Faro 上报路由双前缀契约。

回归背景：`install_spa_routes` 只注册 `POST /faro/collect`，而线上仍有旧前端产物按
`POST /api/faro/collect` 上报——该请求路径命中 GET 兜底路由（`@app.get("/{path:path}")`）
但方法不被允许，Starlette 在路由匹配阶段即终止为 405（31 字节
`{"detail":"Method Not Allowed"}`），前端 RUM 数据全丢（6,078 条/日 405 WARNING）。

本契约把「双前缀等价」钉死：
- 两条 POST 路径都注册且指向**同一 endpoint**（禁止复制实现造成行为漂移）；
- 两路径均不返回 405；未配 `GRAPE_FARO_UPSTREAM` 时均 503 且响应体一致；
- 跨源 403、超限 413 分支两路径行为一致（前缀不同不得绕过安全语义）；
- 配置上游时 204 透传对两前缀等价；
- GET 两个前缀都不是上报通道：`/api/faro/collect` 走 `api/` 前缀兜底 404，
  `/faro/collect` 命中 SPA 兜底 200 HTML（既有页面语义，不在本单范围）；
- `api/` 前缀的其他未注册路径仍 404（兜底语义不漂移）；
- 访问日志把两前缀的 feature-off 503 都记为 debug，不升级为 ERROR。
"""
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.testclient import TestClient


def _spa_app(monkeypatch, upstream: str | None = None) -> FastAPI:
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", upstream or "", raising=True)
    app = FastAPI()
    spa.install_spa_routes(app)
    return app


def _post_route_endpoints(app: FastAPI) -> dict:
    """(path, method) → endpoint 对象，用于断言两条路由键复用同一处理器。"""
    out = {}
    for r in app.routes:
        if isinstance(r, APIRoute) and "POST" in r.methods:
            out[r.path] = r.endpoint
    return out


def test_both_prefixes_registered_on_same_endpoint(monkeypatch):
    """两条 POST 路由键都存在，且指向同一个 handler 对象（复用而非复制实现）。"""
    endpoints = _post_route_endpoints(_spa_app(monkeypatch))
    assert endpoints.get("/faro/collect").__name__ == "faro_collect_proxy", endpoints
    assert endpoints.get("/api/faro/collect").__name__ == "faro_collect_proxy", endpoints
    assert endpoints["/faro/collect"] is endpoints["/api/faro/collect"]


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_post_never_405_and_disabled_503(monkeypatch, path):
    """核心回归：POST 不再 405；未配上游时两路径均 503 且响应体一致。"""
    client = TestClient(_spa_app(monkeypatch, upstream=None))
    r = client.post(path, content=b"{}", headers={"content-type": "application/json"})
    assert r.status_code == 503, f"{path} 应 503 disabled（未配 GRAPE_FARO_UPSTREAM）"
    assert r.text == '{"error":"faro relay disabled"}'


def test_disabled_bodies_identical_across_prefixes(monkeypatch):
    """两路径 503 响应体逐字节一致（等价性，而非各自实现凑巧同码）。"""
    client = TestClient(_spa_app(monkeypatch, upstream=None))
    a = client.post("/faro/collect", content=b"{}", headers={"content-type": "application/json"})
    b = client.post("/api/faro/collect", content=b"{}", headers={"content-type": "application/json"})
    assert a.status_code == b.status_code == 503
    assert a.text == b.text


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_cross_origin_denied_403(monkeypatch, path):
    """同源校验对两前缀同等生效：Origin host 不一致 → 403。"""
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", "http://127.0.0.1:9/collect", raising=True)
    monkeypatch.setattr(spa, "_FARO_STRICT_ORIGIN", True, raising=True)
    client = TestClient(_spa_app(monkeypatch, upstream="http://127.0.0.1:9/collect"))
    r = client.post(path, content=b"{}", headers={
        "content-type": "application/json",
        "origin": "http://evil.example.com",
    })
    assert r.status_code == 403, f"{path} 跨源应 403"
    assert "cross-origin denied" in r.text


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_payload_too_large_413(monkeypatch, path):
    """content-length 预判限体对两前缀同等生效。"""
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", "http://127.0.0.1:9/collect", raising=True)
    monkeypatch.setattr(spa, "_FARO_MAX_BODY", 16, raising=True)
    client = TestClient(_spa_app(monkeypatch, upstream="http://127.0.0.1:9/collect"))
    r = client.post(path, content=b"x" * 64, headers={"content-type": "application/json"})
    assert r.status_code == 413, f"{path} 超限应 413"
    assert "payload too large" in r.text


def test_get_methods_do_not_return_2xx(monkeypatch):
    """方法面不漂移：GET 两路径都不得 2xx（/faro/collect 兜底 200 是 SPA 页面语义，
    /api 前缀不应吃到兜底页面；本契约只钉「GET 不得成为上报通道」）。"""
    client = TestClient(_spa_app(monkeypatch, upstream=None))
    # GET /faro/collect 命中 SPA 兜底（200 HTML）是既有语义，不在本单范围；
    # GET /api/faro/collect 未注册 GET，且 api/ 前缀兜底走 404 分支。
    r = client.get("/api/faro/collect")
    assert r.status_code == 404, r.status_code


def test_other_api_prefix_paths_still_404(monkeypatch):
    """兜底语义不漂移：api/ 前缀的未注册路径仍 404（POST 不再因兜底 GET 变 405 的
    裁判范围仅限 faro collect，其他 api 路径保持原行为）。"""
    client = TestClient(_spa_app(monkeypatch, upstream=None))
    assert client.get("/api/definitely-not-registered").status_code == 404


def test_frontend_collect_url_constant_matches_backend():
    """前端单一常量口径：faro.js 的上报端点 = 无前缀 /faro/collect。"""
    import re
    from pathlib import Path

    faro_js = (Path(__file__).resolve().parents[2]
               / "src" / "api" / "frontend" / "shell" / "js" / "faro.js").read_text(
                   encoding="utf-8")
    m = re.search(r"var\s+FARO_COLLECT_URL\s*=\s*'([^']+)'", faro_js)
    assert m, "faro.js 应以 FARO_COLLECT_URL 单一常量表达上报端点"
    assert m.group(1) == "/faro/collect", m.group(1)
    # 不允许字面量散落（常量收口后 initializeFaro 只经 FARO_COLLECT_URL）
    assert "url: '/faro/collect'" not in faro_js


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_upstream_2xx_passthrough_both_prefixes(monkeypatch, path):
    """配置上游时两前缀都按上游状态码透传（204），不是只有拒绝面等价。"""
    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):  # 静默
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        upstream = f"http://127.0.0.1:{port}/collect"
        client = TestClient(_spa_app(monkeypatch, upstream=upstream))
        r = client.post(path, json={"events": []})
        assert r.status_code == 204, f"{path} 应透传上游 204"
    finally:
        srv.shutdown()


def _install_server_common(app):
    from src.api import server_common
    server_common._attach_request_log(app)


def _install_middleware(app):
    from src.api import middleware
    middleware.install_request_middleware(app)


@pytest.mark.parametrize("install", [_install_server_common, _install_middleware])
@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_feature_off_503_logged_debug_for_both_prefixes(install, path, monkeypatch, caplog):
    """未配上游时两前缀的 503 访问日志都降为 debug，不升级为 ERROR（feature-off 噪音）。"""
    import logging

    app = _spa_app(monkeypatch, upstream=None)
    install(app)
    client = TestClient(app)

    with caplog.at_level(logging.DEBUG, logger="devops-bot"):
        r = client.post(path, content=b"{}", headers={"content-type": "application/json"})

    assert r.status_code == 503
    records = [rec for rec in caplog.records
               if path in rec.getMessage() and "status=503" in rec.getMessage()]
    assert len(records) == 1, [(rec.levelname, rec.getMessage()) for rec in records]
    assert records[0].levelno == logging.DEBUG, (records[0].levelname, records[0].getMessage())
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records), \
        [(rec.levelname, rec.getMessage()) for rec in caplog.records if rec.levelno >= logging.ERROR]
