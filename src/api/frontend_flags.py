"""前端功能开关（Issue #3395）——服务端单一下发源。

背景：插件市场已默认上线，对外演示时需要可按需关闭前端入口，但**后端
``/api/plugins*`` API 与插件/凭据数据必须保留**。为避免前端各视图自行解析
env/cookie 造成前后端判断不一致，这里在渲染 shell HTML 时注入唯一全局标记
``window.__FEATURES__``；flag=0 时同时把侧边栏插件入口整块移出 HTML（不是
``display:none`` 遮盖）。

env：
- ``GRAPE_FEATURE_PLUGINS``：默认 ``1``（开启）。仅 ``0/false/no/off`` 视为关闭。
- ``GRAPE_FE_SIDEBAR_FILL_FIRST_DELAY_MS`` / ``_INTERVAL_MS`` / ``_MAX_TRIES``：
  侧边栏仓库下拉首屏兜底填充的节奏（Issue #4962），默认 900 / 1200 / 4。
- ``GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS`` / ``GRAPE_FE_UI_DRAG_THRESHOLD_PX`` /
  ``GRAPE_FE_PAGE_SIZE_DEFAULT`` / ``GRAPE_FE_PAGE_SIZES``：
  前端交互阈值与分页档位（B2 待定数值），默认 200 / 4 / 12 / 12,24,48。
"""
from __future__ import annotations

import json
import os
import re

# 显式关闭语义；其余任何值（含缺省/空串）都按默认开启处理，保证默认零变化。
_OFF_VALUES = {"0", "false", "no", "off", "disable", "disabled"}

# 注（PR #3058 导航改造）：原先 flag=0 时服务端在此摘除侧边栏 nav-plugins 整块。
# 导航收敛为「市场」聚合入口（nav-scene-market，场景/技能/插件共用）后，插件
# 入口门控已由前端 PluginMarketView/市场页的 v-if="showPlugins"（读
# window.__FEATURES__.plugins）接管——服务端不再摘任何导航块，正则退役删除。


def plugins_enabled() -> bool:
    """插件市场前端入口是否开启（默认开启）。"""
    raw = os.environ.get("GRAPE_FEATURE_PLUGINS", "1")
    return str(raw).strip().lower() not in _OFF_VALUES


def feature_flags() -> dict:
    """当前全局特性标记（前端统一从 ``window.__FEATURES__`` 读取）。"""
    flags = {"plugins": plugins_enabled(), "sidebar_fill": sidebar_fill_config(),
             "ui": ui_config()}
    # [DevBox 第四卡 12-02] admin 配置了 devbox_relay_url 才开第四卡（门控判据：
    # meta 有值；见 routes/devbox.py devbox_auto_provision_enabled）。fail-open False
    # 不合适（会把未配置实例的用户引到 404），这里 meta 读失败=视为未配置。
    try:
        from src.domains.mgmt.user.db import get_meta_value
        flags["devbox_auto"] = bool((get_meta_value("devbox_relay_url") or "").strip())
    except Exception:
        flags["devbox_auto"] = False
    return flags


# ---- Issue #4962：侧边栏仓库下拉首屏兜底填充节奏 ----
# 架构守护 B2（魔鬼数字）：这段节奏原先写死在 shell JS 里，来源标注为「未定」。
# 现在改为**配置项**——服务端在这里下发默认值，部署侧可用 env 覆盖，不用重打前端产物：
#   GRAPE_FE_SIDEBAR_FILL_FIRST_DELAY_MS / _INTERVAL_MS / _MAX_TRIES
# 默认值 900ms / 1200ms / 4 次是「首屏一次身份刷新往返 + 数轮重试」的量级起点；
# 0 托管仓库账号由前端 ``_sidebarEmptyConfirmed`` 首轮即收敛，不会按间隔空打
# ``/orgs`` + ``/repos/managed``，所以默认值偏保守只会多等几秒，不会持续打接口。
# 每项做区间钳制，避免 env 写错（负值/超大值）让看门狗空转或永不重试。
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
    """侧边栏兜底填充节奏（env 覆盖 + 区间钳制；非法值回落默认）。"""
    out: dict = {}
    for key, env_name, default, low, high in _SIDEBAR_FILL_ENV:
        out[key] = _bounded_env_int(env_name, default, low, high)
    return out


# ---- B2 待定数值：前端交互阈值与分页档位 ----
# 架构守护 B2（魔鬼数字）：这些值原先散落在 shell JS / Vue 视图里，来源均未命中。
# 现在改为**配置项**——服务端在这里下发（window.__FEATURES__.ui），部署侧可用 env 覆盖，
# 不用重打前端产物：GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS / GRAPE_FE_UI_DRAG_THRESHOLD_PX /
# GRAPE_FE_PAGE_SIZE_DEFAULT / GRAPE_FE_PAGE_SIZES（逗号分隔）。
# 默认值只是临时工作值，不是已定论：<undecided: 需交互可用性测试/明确产品要求>、
# <undecided: 需列表页性能与可用性测试/明确产品要求>；rationale 与测量方法登记见
# docs/10-design/grape-context/pending-values.md。
_UI_ENV = (
    ("hover_close_delay_ms", "GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS", 200, 0, 5000),
    ("drag_threshold_px", "GRAPE_FE_UI_DRAG_THRESHOLD_PX", 4, 0, 100),
    ("page_size_default", "GRAPE_FE_PAGE_SIZE_DEFAULT", 12, 1, 200),
)
_PAGE_SIZES_ENV = "GRAPE_FE_PAGE_SIZES"
_PAGE_SIZE_MIN = 1
_PAGE_SIZE_MAX = 200
# 临时默认档位，登记见 docs/10-design/grape-context/pending-values.md「PAGE_SIZES」。
_PAGE_SIZES_DEFAULT = (12, 24, 48)


def page_sizes_config() -> list[int]:
    """分页档位（env 逗号分隔覆盖；非法/空回落默认；单项区间钳制、去重保序）。"""
    raw = str(os.environ.get(_PAGE_SIZES_ENV, "")).strip()
    out: list[int] = []
    if raw:
        try:
            for part in raw.split(","):
                value = max(_PAGE_SIZE_MIN, min(_PAGE_SIZE_MAX, int(part.strip())))
                if value not in out:
                    out.append(value)
        except ValueError:
            out = []
    if not out:
        out = list(_PAGE_SIZES_DEFAULT)
    return out


def ui_config() -> dict:
    """前端交互阈值与分页档位（env 覆盖 + 区间钳制；非法值回落临时默认）。"""
    out: dict = {}
    for key, env_name, default, low, high in _UI_ENV:
        out[key] = _bounded_env_int(env_name, default, low, high)
    out["page_sizes"] = page_sizes_config()
    if out["page_size_default"] not in out["page_sizes"]:
        out["page_size_default"] = min(
            out["page_sizes"], key=lambda n: (abs(n - out["page_size_default"]), n))
    return out


def _flags_script() -> str:
    payload = json.dumps(feature_flags(), ensure_ascii=False, separators=(",", ":"))
    return f"<script>window.__FEATURES__={payload};</script>"


def apply_feature_flags(html: str) -> str:
    """在 shell HTML 上应用特性开关（幂等）。

    - 注入 ``window.__FEATURES__``（单一下发源，位置在 ``</head>`` 前，早于各视图 chunk）；
    - flag=0：根 ``<html>`` 打 ``data-plugins-off="1"``；插件入口门控由前端
      ``v-if="showPlugins"`` 按 ``__FEATURES__.plugins`` 收敛（导航聚合入口
      nav-scene-market 场景/技能/插件共用，服务端不摘导航块）。
    """
    if "window.__FEATURES__" not in html:
        html = html.replace("</head>", _flags_script() + "</head>", 1)

    if not plugins_enabled():
        if 'data-plugins-off="1"' not in html:
            html = re.sub(r"<html\b", '<html data-plugins-off="1"', html, count=1)

    return html


# ---- 前端 RUM（Faro）注入开关 ----
# 上报反代 /faro/collect 的上游必须由 ``GRAPE_FARO_UPSTREAM`` 显式提供（Alloy
# faro.receiver）；未配置时反代固定 503，此时前端仍注入 SDK 只会每会话打空包
# → 这里在渲染 shell HTML 时整块移除（配了上游即自动恢复，无需改代码）。
_FARO_SCRIPT_RE = re.compile(
    r"[ \t]*<script[^>]*src=\"/static/js/vendor/faro-web-sdk\.iife\.js[^\"]*\"[^>]*>\s*</script>[ \t]*(?:<!--.*?-->)?[ \t]*\r?\n"
    r"[ \t]*<script[^>]*src=\"/static/js/vendor/faro-web-tracing\.iife\.js[^\"]*\"[^>]*>\s*</script>[ \t]*(?:<!--.*?-->)?[ \t]*\r?\n"
    r"[ \t]*<script[^>]*src=\"/static/js/faro\.js[^\"]*\"[^>]*>\s*</script>[ \t]*(?:<!--.*?-->)?[ \t]*\r?\n?",
    re.DOTALL,
)


def faro_enabled() -> bool:
    """前端 RUM 是否开启（= 反代上游是否配置）。"""
    return bool(os.environ.get("GRAPE_FARO_UPSTREAM", "").strip())


def apply_faro_toggle(html: str) -> str:
    """未配上游时移除 shell HTML 中的 Faro 脚本块（幂等）。"""
    if faro_enabled():
        return html
    return _FARO_SCRIPT_RE.sub("", html, count=1)