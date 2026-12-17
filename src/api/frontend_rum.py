"""shell HTML 的 RUM 运行上下文注入（Issue #4808）——服务端单一下发源。

``shell/js/faro.js`` 的环境/版本只有两条来源：``<meta name="grape-env">`` 与
``documentElement[data-version]``（或 ``window.GRAPE_VERSION``）。两者缺失时它回落
``dev``、回环地址回落 ``local``——那是「未注入」的语义，不能承载生产环境与发版号的
上报。本模块在渲染 shell HTML 时补上这两个值。

环境判据只看**浏览器地址栏里的主机名**（请求 Host，nginx 反代保真），与前端
``location.hostname`` 的判据同源：回环主机名 → ``local``；其余按
``security_config.is_production()``（``configs/security.json`` 的 ``env=production``，
与生产安全门禁同一个开关）→ ``prod`` / ``dev``。

判据不取 TCP 对端地址：生产页面经 nginx 进来时对端恒为 ``127.0.0.1``，按对端判会把
生产流量整体标成 ``local``。也不按域名硬编码环境——域名一变即静默错标。

版本判据 ``GRAPE_VERSION`` > ``GIT_COMMIT`` > 安装包版本 > ``unknown``，恒非空：
前端只在拿不到值时回落 ``dev``，因此服务端必须给出真实值，``unknown`` 与 ``dev``
的区别是「已注入但部署侧未声明版本」对「未注入」。
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from html import escape as _html_escape
from urllib.parse import urlsplit

from src.kernel import security_config

#: 回环主机名（与 faro.js 的 location.hostname 判据一致）
LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "::1", "localhost"})

#: 版本来源，按优先级排列
_VERSION_ENV_SOURCES = ("GRAPE_VERSION", "GIT_COMMIT")

_HTML_TAG_RE = re.compile(r"<html\b[^>]*>", re.IGNORECASE)


def hostname_of(host: str) -> str:
    """Host 头 → 小写主机名（去端口、拆 IPv6 方括号）。无法解析时返回空串。"""
    raw = (host or "").strip()
    if not raw:
        return ""
    try:
        return (urlsplit(f"//{raw}").hostname or "").lower()
    except ValueError:
        return ""


def is_loopback_hostname(hostname: str) -> bool:
    """主机名是否指本机（``*.localhost`` 也算：浏览器就是这么解析的）。"""
    name = (hostname or "").strip().lower()
    if not name:
        return False
    return name in LOOPBACK_HOSTNAMES or name.endswith(".localhost")


def rum_environment(request_host: str = "") -> str:
    """RUM 事件上报的环境标识：``local`` / ``prod`` / ``dev``。"""
    if is_loopback_hostname(hostname_of(request_host)):
        return "local"
    return "prod" if security_config.is_production() else "dev"


@lru_cache(maxsize=1)
def _installed_version() -> str:
    """安装包版本（``pip install -e .`` 下即 pyproject 的 version）。"""
    try:
        from importlib.metadata import version as _dist_version
        return _dist_version("grape")
    except Exception:
        return "unknown"


def app_version() -> str:
    """RUM 事件上报的版本：发布 tag > 构建号 > 安装包版本 > ``unknown``。"""
    for env_name in _VERSION_ENV_SOURCES:
        value = (os.environ.get(env_name) or "").strip()
        if value:
            return value
    return _installed_version()


def apply_rum_env(html: str, request_host: str = "") -> str:
    """在 shell HTML 上注入 ``grape-env`` meta 与 ``<html data-version>``（幂等）。

    模板自带同名 meta 或 data-version 时保持原样：部署侧手改的取值优先于运行时判据，
    重渲染不会把它覆盖掉。
    """
    if 'name="grape-env"' not in html:
        meta = '<meta name="grape-env" content="%s">' % _html_escape(
            rum_environment(request_host), quote=True)
        html = html.replace("</head>", meta + "</head>", 1)

    version = _html_escape(app_version(), quote=True)

    def _stamp(match: "re.Match[str]") -> str:
        tag = match.group(0)
        if "data-version" in tag:
            return tag
        return tag[:-1] + f' data-version="{version}">'

    return _HTML_TAG_RE.sub(_stamp, html, count=1)