import os
import re

from src.api import frontend_flags

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
APP_JS = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "app.js")

_HTML = "<html><head><title>t</title></head><body></body></html>"


def _flags_with(**env):
    saved = {}
    for key, value in env.items():
        saved[key] = os.environ.get(key)
        os.environ[key] = str(value)
    try:
        return frontend_flags.feature_flags()
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_sidebar_fill_defaults_are_server_owned():
    cfg = frontend_flags.sidebar_fill_config()
    assert cfg == {"first_delay_ms": 900, "interval_ms": 1200, "max_tries": 4}


def test_sidebar_fill_env_override_applies():
    payload = _flags_with(
        GRAPE_FE_SIDEBAR_FILL_FIRST_DELAY_MS="1500",
        GRAPE_FE_SIDEBAR_FILL_INTERVAL_MS="800",
        GRAPE_FE_SIDEBAR_FILL_MAX_TRIES="6",
    )
    assert payload["sidebar_fill"] == {
        "first_delay_ms": 1500, "interval_ms": 800, "max_tries": 6}


def test_sidebar_fill_env_is_clamped_and_bad_value_falls_back():
    clamped = _flags_with(
        GRAPE_FE_SIDEBAR_FILL_FIRST_DELAY_MS="-5",
        GRAPE_FE_SIDEBAR_FILL_INTERVAL_MS="999999",
        GRAPE_FE_SIDEBAR_FILL_MAX_TRIES="99",
    )["sidebar_fill"]
    assert clamped == {"first_delay_ms": 0, "interval_ms": 60000, "max_tries": 10}

    bad = _flags_with(
        GRAPE_FE_SIDEBAR_FILL_FIRST_DELAY_MS="abc",
        GRAPE_FE_SIDEBAR_FILL_INTERVAL_MS="",
        GRAPE_FE_SIDEBAR_FILL_MAX_TRIES="",
    )["sidebar_fill"]
    assert bad == {"first_delay_ms": 900, "interval_ms": 1200, "max_tries": 4}


def test_shell_html_carries_sidebar_fill_from_single_source():
    html = frontend_flags.apply_feature_flags(_HTML)
    assert "window.__FEATURES__=" in html
    assert '"sidebar_fill":' in html
    assert '"first_delay_ms"' in html and '"max_tries"' in html


def test_shell_js_reads_injected_config_and_keeps_no_bare_constants():
    with open(APP_JS, encoding="utf-8") as fh:
        src = fh.read()
    assert "window.__FEATURES__.sidebar_fill" in src
    assert "firstDelayMs" in src and "intervalMs" in src and "maxTries" in src
    assert not re.search(r"var SIDEBAR_FILL_(FIRST_DELAY_MS|INTERVAL_MS|MAX_TRIES)\s*=", src)
