"""Issue #4808：shell 渲染注入 RUM 环境/版本（`app_environment`/`app_version` 不再恒 dev）。

缺陷形态：`shell/js/faro.js` 从 `<meta name="grape-env">` 与
`documentElement[data-version]` 读环境/版本，服务端从未注入，生产事件因此恒为
`app_environment=dev` + `app_version=dev`。

用例打的是真实服务路径（`GET /` → `attach_frontend` 的 SPA 响应），断言落在返回的
HTML 上：注入这段逻辑一旦从渲染链路上掉线，这里必红。
"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import frontend_rum
from src.kernel import security_config

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "src/api/frontend/shell/index.html"

PUBLIC_HOST = "www.grapedev.cn"


@pytest.fixture()
def client():
    from src.api.main import app
    return TestClient(app)


def _set_env(monkeypatch, production: bool):
    monkeypatch.setattr(security_config, "get_env",
                        lambda: "production" if production else "development")


def _body(client, host: str) -> str:
    resp = client.get("/", headers={"host": host})
    assert resp.status_code == 200
    return resp.text


def test_production_shell_carries_environment_and_version(client, monkeypatch):
    _set_env(monkeypatch, production=True)
    monkeypatch.setenv("GRAPE_VERSION", "v2026.12.17")

    body = _body(client, PUBLIC_HOST)

    assert '<meta name="grape-env" content="prod">' in body
    assert 'data-version="v2026.12.17"' in body


def test_local_request_is_labelled_local_even_in_production(client, monkeypatch):
    _set_env(monkeypatch, production=True)

    body = _body(client, "localhost:38081")

    assert '<meta name="grape-env" content="local">' in body


def test_non_production_shell_reports_dev(client, monkeypatch):
    _set_env(monkeypatch, production=False)

    body = _body(client, PUBLIC_HOST)

    assert '<meta name="grape-env" content="dev">' in body


def test_version_prefers_release_tag_over_commit(monkeypatch):
    monkeypatch.setenv("GRAPE_VERSION", "v2.2.0")
    monkeypatch.setenv("GIT_COMMIT", "bb7b4cd")

    assert frontend_rum.app_version() == "v2.2.0"


def test_version_falls_back_to_commit_without_release_tag(monkeypatch):
    monkeypatch.delenv("GRAPE_VERSION", raising=False)
    monkeypatch.setenv("GIT_COMMIT", "bb7b4cd")

    assert frontend_rum.app_version() == "bb7b4cd"


def test_injection_is_idempotent():
    once = frontend_rum.apply_rum_env(INDEX.read_text(encoding="utf-8"), PUBLIC_HOST)

    assert frontend_rum.apply_rum_env(once, "localhost") == once