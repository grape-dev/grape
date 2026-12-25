from __future__ import annotations

import json
import os
import re

_OFF_VALUES = {"0", "false", "no", "off", "disable", "disabled"}



def plugins_enabled() -> bool:
    raw = os.environ.get("GRAPE_FEATURE_PLUGINS", "1")
    return str(raw).strip().lower() not in _OFF_VALUES


def feature_flags() -> dict:
    flags = {"plugins": plugins_enabled(), "sidebar_fill": sidebar_fill_config(),
             "ui": ui_config()}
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


def _bounded_env_int(env_name: str, default: int, low: int, high: int) -> int:
    raw = str(os.environ.get(env_name, "")).strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(low, min(high, value))


def sidebar_fill_config() -> dict:
    out: dict = {}
    for key, env_name, default, low, high in _SIDEBAR_FILL_ENV:
        out[key] = _bounded_env_int(env_name, default, low, high)
    return out


_UI_UNDECIDED_HOVER = "<undecided: 需要交互可用性测试/明确产品要求>"
_UI_UNDECIDED_DRAG = "<undecided: 需要交互可用性测试/明确产品要求>"
_UI_UNDECIDED_PAGE_DEFAULT = "<undecided: 需要列表页性能与可用性测试/明确产品要求>"
_UI_UNDECIDED_PAGE_SIZES = "<undecided: 需要列表页性能与可用性测试/明确产品要求>"

_UI_INT_ENV = (
    ("hover_close_delay_ms", "GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS", _UI_UNDECIDED_HOVER),
    ("drag_threshold_px", "GRAPE_FE_UI_DRAG_THRESHOLD_PX", _UI_UNDECIDED_DRAG),
    ("page_size_default", "GRAPE_FE_PAGE_SIZE_DEFAULT", _UI_UNDECIDED_PAGE_DEFAULT),
)
_PAGE_SIZES_ENV = "GRAPE_FE_PAGE_SIZES"

_NON_NEGATIVE_INT_RE = re.compile(r"\d+")
_POSITIVE_INT_RE = re.compile(r"\d*[1-9]\d*")


def _env_non_negative_int(env_name: str) -> int | None:
    raw = str(os.environ.get(env_name, "")).strip()
    if not raw or not _NON_NEGATIVE_INT_RE.fullmatch(raw):
        return None
    return int(raw)


def _env_positive_int(env_name: str) -> int | None:
    raw = str(os.environ.get(env_name, "")).strip()
    if not raw or not _POSITIVE_INT_RE.fullmatch(raw):
        return None
    return int(raw)


def page_sizes_config() -> list[int] | str:
    raw = str(os.environ.get(_PAGE_SIZES_ENV, "")).strip()
    if not raw:
        return _UI_UNDECIDED_PAGE_SIZES
    out: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token or not _POSITIVE_INT_RE.fullmatch(token):
            return _UI_UNDECIDED_PAGE_SIZES
        value = int(token)
        if value not in out:
            out.append(value)
    return out if out else _UI_UNDECIDED_PAGE_SIZES


def ui_config() -> dict:
    out: dict = {}
    for key, env_name, placeholder in _UI_INT_ENV:
        value = (_env_positive_int(env_name)
                 if key == "page_size_default" else _env_non_negative_int(env_name))
        out[key] = value if value is not None else placeholder
    sizes = page_sizes_config()
    out["page_sizes"] = sizes
    if isinstance(sizes, list) and isinstance(out["page_size_default"], int):
        if out["page_size_default"] not in sizes:
            out["page_sizes"] = sorted(sizes + [out["page_size_default"]])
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