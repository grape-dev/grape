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
- ``GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS`` / ``GRAPE_FE_UI_DRAG_THRESHOLD_PX``：
  前端交互阈值（B2 待定数值）；未配置或非法时下发
  ``<undecided: ...>`` 占位，不写入具体默认值。
- ``GRAPE_FE_PAGE_SIZE_DEFAULT`` / ``GRAPE_FE_PAGE_SIZES``：
  列表分页默认档位，已明确产品要求为默认 12、选项 12/24/48；env 仍可覆盖。
- ``GRAPE_FE_TEMPLATE_PAGE_SIZE_DEFAULT`` / ``GRAPE_FE_TEMPLATE_PAGE_SIZES``：
  模板页分页默认档位，与需求表格一致默认 10、选项 10/20/50/100；env 仍可覆盖。
- ``GRAPE_FE_SCENE_AI_POLL_INTERVAL_MS`` / ``GRAPE_FE_SCENE_AI_POLL_MAX_MS``：
  Loop「AI 快速编辑」的轮询节奏（PR #4659 B2）；未配置时下发占位，前端把该能力
  置为不可用，而不是按代码里的默认节奏硬跑未测量值。
- ``GRAPE_FE_OBS_REPO_PIPELINE_POLL_MAX_COUNT`` / ``_POLL_INTERVAL_MS`` /
  ``_GARBAGE_RATE_ALERT`` / ``_GARBAGE_RATE_WARN`` / ``_SUCCESS_RATE_GOOD`` /
  ``_SUCCESS_RATE_WARN``：观测「本仓流水线」轮询与分级阈值（env 覆盖，缺省
  90 次 / 2000ms，垃圾率 5% / 3%，成功率 85% / 70%）。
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


def beta_apply_enabled() -> bool:
    """内测申请入口是否开启。

    该入口只在配了外部审核控制台时才有意义：``/api/settings/beta-apply/submit``
    会把账号、邮箱、手机号、申请理由与问卷内容 POST 到 ``ADMIN_CONSOLE_URL`` 的
    ``/api/admin/beta-apply/submit``。私有化/内网部署不配置该地址，入口点进去
    必然 503，且申请内容本就不应离开内网——因此默认按"控制台是否配置"判据关闭，
    而不是永久摆放一个必然失败的入口。``GRAPE_FEATURE_BETA_APPLY=0`` 可显式关闭。
    """
    raw = str(os.environ.get("GRAPE_FEATURE_BETA_APPLY", "1")).strip().lower()
    if raw in _OFF_VALUES:
        return False
    return bool(str(os.environ.get("ADMIN_CONSOLE_URL", "")).strip()
                and str(os.environ.get("ADMIN_BETA_APPLY_API_KEY", "")).strip())


def feature_flags() -> dict:
    """当前全局特性标记（前端统一从 ``window.__FEATURES__`` 读取）。"""
    flags = {"plugins": plugins_enabled(), "sidebar_fill": sidebar_fill_config(),
             "ui": ui_config(), "scene_ai": scene_ai_config(),
             "repo_pipeline": repo_pipeline_config(),
             "beta_apply": beta_apply_enabled()}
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
# 五源来源未确认前不下发具体默认值/钳制边界：未配置或非法时保留
# <undecided: ...> 占位，仅部署 env 显式提供合法值时下发；登记见
# docs/10-design/grape-context/pending-values.md。
_UI_UNDECIDED_HOVER = "<undecided: 需要交互可用性测试/明确产品要求>"
_UI_UNDECIDED_DRAG = "<undecided: 需要交互可用性测试/明确产品要求>"

# ---- PR #4659 B2：Loop「AI 快速编辑」的轮询节奏 ----
# 这两项原先写死在前端（1200ms / 90000ms），没有实测也没有带编号的产品要求支撑，
# 架构守护按 B2 判 Critical。现改为**服务端下发配置项**：
#   GRAPE_FE_SCENE_AI_POLL_INTERVAL_MS / GRAPE_FE_SCENE_AI_POLL_MAX_MS
# 未配置时下发 <undecided: ...> 占位 → 前端据此把 AI 快速编辑整块置灰并提示，
# 不落任何未测量的默认节奏（与传统 > 分页未配置即关闭同一口径）。
# 待测量：<undecided: 需要单次 LLM 生成耗时分布（P50/P95）与网关限流阈值实测>。
_UI_UNDECIDED_SCENE_AI_POLL = "<undecided: 需要单次 LLM 生成耗时分布与网关限流阈值实测>"
_SCENE_AI_ENV = (
    ("poll_interval_ms", "GRAPE_FE_SCENE_AI_POLL_INTERVAL_MS", _UI_UNDECIDED_SCENE_AI_POLL),
    ("poll_max_ms", "GRAPE_FE_SCENE_AI_POLL_MAX_MS", _UI_UNDECIDED_SCENE_AI_POLL),
)


def scene_ai_config() -> dict:
    """AI 快速编辑轮询节奏（env 覆盖；未配置/非法 → 占位串，前端视为不可用）。"""
    out: dict = {}
    for key, env_name, placeholder in _SCENE_AI_ENV:
        value = _env_positive_int(env_name)
        out[key] = value if value is not None else placeholder
    return out


_REPO_PIPELINE_INT_ENV = (
    ("poll_max_count", "GRAPE_FE_OBS_REPO_PIPELINE_POLL_MAX_COUNT", 90),
    ("poll_interval_ms", "GRAPE_FE_OBS_REPO_PIPELINE_POLL_INTERVAL_MS", 2000),
)
_REPO_PIPELINE_RATIO_ENV = (
    ("garbage_rate_alert", "GRAPE_FE_OBS_REPO_PIPELINE_GARBAGE_RATE_ALERT", 0.05),
    ("garbage_rate_warn", "GRAPE_FE_OBS_REPO_PIPELINE_GARBAGE_RATE_WARN", 0.03),
    ("success_rate_good", "GRAPE_FE_OBS_REPO_PIPELINE_SUCCESS_RATE_GOOD", 0.85),
    ("success_rate_warn", "GRAPE_FE_OBS_REPO_PIPELINE_SUCCESS_RATE_WARN", 0.70),
)


def _env_ratio(env_name: str) -> float | None:
    raw = str(os.environ.get(env_name, "")).strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 0 <= value <= 1 else None


def repo_pipeline_config() -> dict:
    """本仓流水线轮询与分级阈值（env 覆盖，缺省使用内置默认值）。"""
    out: dict = {}
    for key, env_name, default in _REPO_PIPELINE_INT_ENV:
        value = _env_positive_int(env_name)
        out[key] = value if value is not None else default
    for key, env_name, default in _REPO_PIPELINE_RATIO_ENV:
        value = _env_ratio(env_name)
        out[key] = value if value is not None else default
    return out

_UI_INT_ENV = (
    ("hover_close_delay_ms", "GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS", _UI_UNDECIDED_HOVER),
    ("drag_threshold_px", "GRAPE_FE_UI_DRAG_THRESHOLD_PX", _UI_UNDECIDED_DRAG),
)
_PAGE_SIZE_DEFAULT_ENV = "GRAPE_FE_PAGE_SIZE_DEFAULT"
_PAGE_SIZES_ENV = "GRAPE_FE_PAGE_SIZES"
_DEFAULT_PAGE_SIZE = 12
_DEFAULT_PAGE_SIZES = (12, 24, 48)
_TEMPLATE_PAGE_SIZE_DEFAULT_ENV = "GRAPE_FE_TEMPLATE_PAGE_SIZE_DEFAULT"
_TEMPLATE_PAGE_SIZES_ENV = "GRAPE_FE_TEMPLATE_PAGE_SIZES"
_DEFAULT_TEMPLATE_PAGE_SIZE = 10
_DEFAULT_TEMPLATE_PAGE_SIZES = (10, 20, 50, 100)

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


def _parse_page_sizes(env_name: str, defaults: tuple[int, ...]) -> list[int]:
    raw = str(os.environ.get(env_name, "")).strip()
    if not raw:
        return list(defaults)
    out: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token or not _POSITIVE_INT_RE.fullmatch(token):
            return list(defaults)
        value = int(token)
        if value not in out:
            out.append(value)
    return out if out else list(defaults)


def page_sizes_config() -> list[int]:
    return _parse_page_sizes(_PAGE_SIZES_ENV, _DEFAULT_PAGE_SIZES)


def template_page_sizes_config() -> list[int]:
    return _parse_page_sizes(_TEMPLATE_PAGE_SIZES_ENV, _DEFAULT_TEMPLATE_PAGE_SIZES)


def ui_config() -> dict:
    out: dict = {}
    for key, env_name, placeholder in _UI_INT_ENV:
        value = _env_non_negative_int(env_name)
        out[key] = value if value is not None else placeholder
    page_default = _env_positive_int(_PAGE_SIZE_DEFAULT_ENV)
    out["page_size_default"] = page_default if page_default is not None else _DEFAULT_PAGE_SIZE
    sizes = page_sizes_config()
    out["page_sizes"] = sizes
    if out["page_size_default"] not in sizes:
        out["page_sizes"] = sorted(sizes + [out["page_size_default"]])
    template_default = _env_positive_int(_TEMPLATE_PAGE_SIZE_DEFAULT_ENV)
    out["template_page_size_default"] = (
        template_default if template_default is not None else _DEFAULT_TEMPLATE_PAGE_SIZE
    )
    template_sizes = template_page_sizes_config()
    out["template_page_sizes"] = template_sizes
    if out["template_page_size_default"] not in template_sizes:
        out["template_page_sizes"] = sorted(template_sizes + [out["template_page_size_default"]])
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