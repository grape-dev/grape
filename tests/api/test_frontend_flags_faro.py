from pathlib import Path

import pytest

from src.api import frontend_flags

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "src/api/frontend/shell/index.html"
FARO_JS = ROOT / "src/api/frontend/shell/js/faro.js"

FARO_SDK = "faro-web-sdk.iife.js"
FARO_TRACING = "faro-web-tracing.iife.js"
FARO_INIT = "/static/js/faro.js"


@pytest.fixture(autouse=True)
def _unset_upstream(monkeypatch):
    monkeypatch.delenv("GRAPE_FARO_UPSTREAM", raising=False)


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def test_real_shell_html_has_faro_block():
    html = _html()
    assert FARO_SDK in html
    assert FARO_TRACING in html
    assert FARO_INIT in html


def test_removes_faro_block_when_upstream_unset():
    html = _html()
    out = frontend_flags.apply_faro_toggle(html)

    assert FARO_SDK not in out
    assert FARO_TRACING not in out
    assert FARO_INIT not in out

    assert "/static/js/api.js" in out
    assert "/static/js/app.js" in out
    assert "/static-vue/viewjs/plugins.js" in out
    assert len(out) < len(html)


def test_keeps_html_unchanged_when_upstream_configured(monkeypatch):
    monkeypatch.setenv("GRAPE_FARO_UPSTREAM", "http://127.0.0.1:12347")
    html = _html()

    assert frontend_flags.faro_enabled() is True
    assert frontend_flags.apply_faro_toggle(html) == html


def test_toggle_is_idempotent():
    once = frontend_flags.apply_faro_toggle(_html())
    assert frontend_flags.apply_faro_toggle(once) == once


def test_faro_js_keeps_runtime_guard():
    src = FARO_JS.read_text(encoding="utf-8")
    assert "__FARO_ENABLED__ === false" in src
