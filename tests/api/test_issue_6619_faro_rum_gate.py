"""Issue #6619：未启用 RUM 时 /faro/collect 不再产生 5xx 噪音，且前端开关单一来源。

回归背景：beta 环境未配 ``GRAPE_FARO_UPSTREAM`` 时反代固定 503，网关 access log 每小时
上百条 ERROR；浏览器缓存旧 HTML 的客户端仍按 5xx 反复重试。修法分两层：
- 服务端：disabled 回 204 + ``X-Grape-Faro: disabled`` + ``Retry-After``，上游故障回
  204 + ``X-Grape-Faro: degraded`` + reason，两者都不落 5xx；
- 前端：``window.__FEATURES__.rum`` 与 ``__FARO_ENABLED__`` 同源，``faro.js`` 任一为
  false 即不初始化。

用真实 shell HTML 与真实路由断言（结构一变就该响），不构造假片段。
"""
import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
FARO_JS = ROOT / "src/api/frontend/shell/js/faro.js"


def _app(monkeypatch, upstream: str = "") -> FastAPI:
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", upstream, raising=True)
    app = FastAPI()
    spa.install_spa_routes(app)
    return app


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_disabled_returns_204_with_identifiable_headers(monkeypatch, path):
    """未配上游 → 204（无响应体）+ 可识别 header + 退避，不再回 503。"""
    r = TestClient(_app(monkeypatch)).post(
        path, content=b"{}", headers={"content-type": "application/json"})

    assert r.status_code == 204
    assert r.content == b"", "204 不得带响应体"
    assert r.headers["X-Grape-Faro"] == "disabled"
    assert r.headers["X-Grape-Faro-Reason"] == "faro_disabled"
    assert int(r.headers["Retry-After"]) > 0


def _shell_html(monkeypatch, upstream: str) -> str:
    if upstream:
        monkeypatch.setenv("GRAPE_FARO_UPSTREAM", upstream)
    else:
        monkeypatch.delenv("GRAPE_FARO_UPSTREAM", raising=False)
    r = TestClient(_app(monkeypatch, upstream=upstream)).get("/")
    assert r.status_code == 200, r.status_code
    return r.text


@pytest.mark.parametrize("upstream", ["", "http://127.0.0.1:12347/collect"])
def test_rum_flag_matches_faro_enabled(monkeypatch, upstream):
    """__FEATURES__.rum 与 __FARO_ENABLED__ 取同一判据（都跟 GRAPE_FARO_UPSTREAM 走）。"""
    html = _shell_html(monkeypatch, upstream)
    expected = upstream != ""

    enabled_marker = re.search(r"window\.__FARO_ENABLED__=(true|false)", html)
    assert enabled_marker, "shell HTML 应注入 __FARO_ENABLED__"
    assert (enabled_marker.group(1) == "true") is expected

    flags = re.search(r"window\.__FEATURES__=(\{.*?\});", html)
    assert flags, "shell HTML 应注入 __FEATURES__"
    assert json.loads(flags.group(1))["rum"] is expected


def test_faro_js_skips_init_on_features_rum_false():
    """faro.js 兼容 __FEATURES__.rum：旧页面只发该标记时也不初始化。"""
    src = FARO_JS.read_text(encoding="utf-8")
    guard = "if (window.__FARO_ENABLED__ === false || FEATURES.rum === false) { return; }"
    assert guard in src