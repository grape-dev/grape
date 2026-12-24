import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient


_SAMPLE_SHELL = (
    '<!DOCTYPE html><html lang="zh-CN"><head><title>x</title></head><body>'
    '<a id="nav-plugins" onclick="app.nav(\'plugins\')"><span class="ic">🧩</span>'
    '<span data-i18n="app.nav.plugins">插件市场</span></a>'
    '<a id="nav-scene-market" onclick="app.nav(\'scene-market\')">场景·技能</a>'
    '</body></html>'
)


def _frontend_app():
    from src.api import spa
    from src.api.deps import require_org_member
    from src.domains.mgmt.routes import plugins

    app = FastAPI()
    app.include_router(plugins.router)
    app.dependency_overrides[require_org_member] = lambda: {"id": 1, "org_id": 0, "username": "t"}
    spa.install_spa_routes(app)
    return app


@pytest.mark.parametrize("raw, expected", [
    ("1", True),
    ("0", False),
    ("true", True),
    ("false", False),
    ("OFF", False),
    ("", True),
])
def test_plugins_enabled_semantics(monkeypatch, raw, expected):
    from src.api import frontend_flags as ff

    monkeypatch.setenv("GRAPE_FEATURE_PLUGINS", raw)
    assert ff.plugins_enabled() is expected


def test_plugins_enabled_defaults_to_on(monkeypatch):
    from src.api import frontend_flags as ff

    monkeypatch.delenv("GRAPE_FEATURE_PLUGINS", raising=False)
    assert ff.plugins_enabled() is True


def test_apply_feature_flags_on_keeps_nav(monkeypatch):
    from src.api import frontend_flags as ff

    monkeypatch.setenv("GRAPE_FEATURE_PLUGINS", "1")
    out = ff.apply_feature_flags(_SAMPLE_SHELL)

    assert "window.__FEATURES__" in out
    assert '"plugins": true' in out or '"plugins":true' in out
    assert 'id="nav-plugins"' in out
    assert "data-plugins-off" not in out


def test_apply_feature_flags_off_marks_html_and_keeps_nav(monkeypatch):
    from src.api import frontend_flags as ff

    monkeypatch.setenv("GRAPE_FEATURE_PLUGINS", "0")
    out = ff.apply_feature_flags(_SAMPLE_SHELL)

    assert "window.__FEATURES__" in out
    assert '"plugins": false' in out or '"plugins":false' in out
    assert 'id="nav-scene-market"' in out, "市场聚合入口不受 plugins flag 影响"
    assert 'id="nav-plugins"' in out, "样例中的旧锚点不再由服务端摘除（门控已移交前端）"
    assert 'data-plugins-off="1"' in out


def test_apply_feature_flags_is_idempotent(monkeypatch):
    from src.api import frontend_flags as ff

    monkeypatch.setenv("GRAPE_FEATURE_PLUGINS", "0")
    once = ff.apply_feature_flags(_SAMPLE_SHELL)
    twice = ff.apply_feature_flags(once)

    assert twice.count("window.__FEATURES__") == 1
    assert twice.count('data-plugins-off="1"') == 1


def test_shell_route_flag_on_keeps_market_entry(monkeypatch):
    monkeypatch.setenv("GRAPE_FEATURE_PLUGINS", "1")
    client = TestClient(_frontend_app())
    r = client.get("/")

    assert r.status_code == 200
    assert 'id="nav-scene-market"' in r.text
    assert '"plugins": true' in r.text or '"plugins":true' in r.text


def test_shell_route_flag_off_keeps_market_entry(monkeypatch):
    monkeypatch.setenv("GRAPE_FEATURE_PLUGINS", "0")
    client = TestClient(_frontend_app())
    r = client.get("/")

    assert r.status_code == 200
    assert 'id="nav-scene-market"' in r.text
    assert '"plugins": false' in r.text or '"plugins":false' in r.text
    assert 'data-plugins-off="1"' in r.text


@pytest.mark.parametrize("flag", ["1", "0"])
def test_plugins_api_available_regardless_of_flag(monkeypatch, flag):
    monkeypatch.setenv("GRAPE_FEATURE_PLUGINS", flag)
    client = TestClient(_frontend_app())
    r = client.get("/api/plugins")

    assert r.status_code == 200, f"flag={flag} 时后端 /api/plugins 必须保留（200）"
    assert "plugins" in r.json()
