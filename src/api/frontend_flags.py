from __future__ import annotations

import json
import os
import re

_OFF_VALUES = {"0", "false", "no", "off", "disable", "disabled"}



def plugins_enabled() -> bool:
    raw = os.environ.get("GRAPE_FEATURE_PLUGINS", "1")
    return str(raw).strip().lower() not in _OFF_VALUES


def feature_flags() -> dict:
    flags = {"plugins": plugins_enabled(), "sidebar_fill": sidebar_fill_config()}
    try:
        from src.domains.mgmt.user.db import get_meta_value
        flags["devbox_auto"] = bool((get_meta_value("devbox_relay_url") or "").strip())
    except Exception:
        flags["devbox_auto"] = False
    return flags


_SIDEBAR_FILL_ENV = (
    ("first_delay_ms", "GRAPE_FE_SIDEBAR_FILL_FIRST_DELAY_MS", 900, 0, 60000),
    ("interval_ms", "GRAPE_FE_SIDEBAR_FILL_INTERVAL_MS", 1200, 50, 60000),
    ("max_tries", "GRAPE_FE_SIDEBAR_FILL_MAX_TRIES", 4, 1, 10),
)


def sidebar_fill_config() -> dict:
    out: dict = {}
    for key, env_name, default, low, high in _SIDEBAR_FILL_ENV:
        raw = str(os.environ.get(env_name, "")).strip()
        try:
            value = int(raw) if raw else default
        except ValueError:
            value = default
        out[key] = max(low, min(high, value))
    return out


def _flags_script() -> str:
    payload = json.dumps(feature_flags(), ensure_ascii=False, separators=(",", ":"))
    return f"<script>window.__FEATURES__={payload};</script>"


def apply_feature_flags(html: str) -> str:
    if "window.__FEATURES__" not in html:
        html = html.replace("</head>", _flags_script() + "</head>", 1)

    if not plugins_enabled():
        if 'data-plugins-off="1"' not in html:
            html = re.sub(r"<html\b", '<html data-plugins-off="1"', html, count=1)

    return html


_FARO_SCRIPT_RE = re.compile(
    r"[ \t]*<script[^>]*src=\"/static/js/vendor/faro-web-sdk\.iife\.js[^\"]*\"[^>]*>\s*</script>[ \t]*(?:<!--.*?-->)?[ \t]*\r?\n"
    r"[ \t]*<script[^>]*src=\"/static/js/vendor/faro-web-tracing\.iife\.js[^\"]*\"[^>]*>\s*</script>[ \t]*(?:<!--.*?-->)?[ \t]*\r?\n"
    r"[ \t]*<script[^>]*src=\"/static/js/faro\.js[^\"]*\"[^>]*>\s*</script>[ \t]*(?:<!--.*?-->)?[ \t]*\r?\n?",
    re.DOTALL,
)


def faro_enabled() -> bool:
    return bool(os.environ.get("GRAPE_FARO_UPSTREAM", "").strip())


def apply_faro_toggle(html: str) -> str:
    if faro_enabled():
        return html
    return _FARO_SCRIPT_RE.sub("", html, count=1)
