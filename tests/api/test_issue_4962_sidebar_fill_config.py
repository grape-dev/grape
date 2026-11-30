"""Issue #4962：侧边栏兜底填充节奏必须是「配置项」而非裸数值（架构守护 B2 回归）。

覆盖：
- ``feature_flags()`` 下发 ``sidebar_fill``（默认 900/1200/4）；
- env 覆盖生效，越界值被钳制，非法值回落默认；
- 服务端渲染 shell HTML 时把它注入 ``window.__FEATURES__``（单一下发源）；
- shell JS 只从 ``window.__FEATURES__.sidebar_fill`` 取值，不再保留 SIDEBAR_FILL_* 裸常量。

运行：python3 -m pytest tests/api/test_issue_4962_sidebar_fill_config.py -q
"""
import os
import re

from src.api import frontend_flags

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
APP_JS = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "app.js")

_HTML = "<html><head><title>t</title></head><body></body></html>"


def _flags_with(**env):
    """在给定 env 下取一次 feature_flags（用完恢复，避免污染其它用例）。"""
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
    # 负延迟会退化成「立刻重试」，超大重试次数会空转打接口：两端都要钳制。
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
    # 原先的三个裸常量必须已被配置读取取代（回退即 B2 不符合项复发）。
    assert not re.search(r"var SIDEBAR_FILL_(FIRST_DELAY_MS|INTERVAL_MS|MAX_TRIES)\s*=", src)