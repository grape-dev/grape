"""shell HTML 的 RUM 运行上下文注入（Issue #4808）——服务端单一下发源。

``shell/js/faro.js`` 的环境/版本只有两条来源：``<meta name="grape-env">`` 与
``documentElement[data-version]``（或 ``window.GRAPE_VERSION``）。两者缺失时它回落
``dev``、回环地址回落 ``local``——那是「未注入」的语义，不能承载生产环境与发版号的
上报。本模块在渲染 shell HTML 时补上这两个值。

环境判据只看**浏览器地址栏里的主机名**（请求 Host，nginx 反代保真），与前端
``location.hostname`` 的判据同源：回环主机名 → ``local``；其余按
``security_config.is_production()``（``configs/security.json`` 的 ``env=production``，
与生产安全门禁同一个开关）→ ``prod`` / ``dev``。

判据依赖前置反代保真转发 ``Host``：反代若改写 Host，生产页面会被标成 ``dev``、本机访问
漏判 ``local``。

版本判据 ``GRAPE_VERSION`` > ``GIT_COMMIT`` > 本仓引擎分发版本 > ``unknown``，恒非空：
前端只在拿不到值时回落 ``dev``，因此服务端必须给出真实值，``unknown`` 与 ``dev``
的区别是「已注入但部署侧未声明版本」对「未注入」。
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from html import escape as _html_escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

from src.kernel import security_config

#: 回环主机名（与 faro.js 的 location.hostname 判据一致）
LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "::1", "localhost"})

#: 版本来源，按优先级排列
_VERSION_ENV_SOURCES = ("GRAPE_VERSION", "GIT_COMMIT")

_HTML_TAG_RE = re.compile(r"<html\b[^>]*>", re.IGNORECASE)
_HEAD_RE = re.compile(r"<head\b[^>]*>(.*?)</head>", re.IGNORECASE | re.DOTALL)
_ENV_META_RE = re.compile(
    r'<meta\b[^>]*\bname\s*=\s*["\']grape-env["\']', re.IGNORECASE)


def hostname_of(host: str) -> str:
    """Host 头 → 小写主机名（去端口、拆 IPv6 方括号）。无法解析时返回空串。

    裸 IPv6（Starlette 的 ``request.url.hostname`` 对 ``[::1]:port`` 返回 ``::1``）
    没有方括号，``urlsplit`` 会把多个 ``:`` 当端口分隔而抛 ``ValueError``；先补方括号。
    """
    raw = (host or "").strip()
    if not raw:
        return ""
    candidate = raw
    if raw.count(":") >= 2 and not raw.startswith("["):
        candidate = f"[{raw}]"
    try:
        return (urlsplit(f"//{candidate}").hostname or "").lower()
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


#: 本仓引擎分发独有的载体：只有本仓的 ``src`` 包才含这些路径。同名 CLI 分发同样
#: 声明 ``top_level=src``、同样装 ``src/*.py``，按「含 src」判归属会取到它的版本号。
_ENGINE_ONLY_PATHS = ("src/api/frontend_rum.py", "src/kernel/")

#: ``direct_url.json`` 里的本仓仓库（``.../grape-dev/grape.git``；``grape-cli`` 不命中）
_ENGINE_REPO_RE = re.compile(r"(?:^|[/:])grape-dev/grape(?:\.git)?/?$")


def _declares_engine_repo(dist) -> bool:
    """分发来源仓库是否为本仓（git 安装的 ``direct_url.json`` 归属证据）。"""
    try:
        raw = dist.read_text("direct_url.json")
        url = (json.loads(raw).get("url") or "") if raw else ""
    except Exception:
        return False
    return bool(_ENGINE_REPO_RE.search(url.strip()))


def _is_editable_engine_install(dist) -> bool:
    """可编辑安装（``pip install -e .``）的 ``direct_url.json`` 归属证据。

    该形态的 files 只有 ``__editable__.grape-*.pth`` 与 dist-info，清单判据必然落空；
    ``dir_info.editable`` 为真时取 ``url`` 的本地路径，路径下存在本仓独有载体即认本仓
    （``grape-cli`` 的可编辑安装不命中）。镜像 ``COPY pyproject.toml`` + ``pip install -e``
    的顺序保证载体在随后 ``COPY . .`` 落入同一目录，运行时判据成立。
    """
    try:
        raw = dist.read_text("direct_url.json")
        info = json.loads(raw) if raw else {}
        if not info.get("dir_info", {}).get("editable"):
            return False
        path = unquote(urlsplit(info.get("url") or "").path)
        if not path:
            return False
        root = Path(path)
        return any((root / marker).exists() for marker in _ENGINE_ONLY_PATHS)
    except Exception:
        return False


def _is_engine_distribution(dist) -> bool:
    """该 ``grape`` 分发是否就是本仓引擎，而非同名的其它制品。

    同名分发可以完全无关（实测某环境 ``grape`` 0.3.3 来自 ``grape-dev/grape-cli``，
    文件清单里的 ``src/cli.py`` 与本仓 ``src/`` 包重名）；把它的版本号报成发布版本，
    看板会按无关数字归因且无告警，与「没有版本就是 dev」等价。归属只认本仓独有的
    载体（本模块自身或 ``src/kernel/``）、指向本仓仓库的 ``direct_url.json``、或
    落在本仓根上的可编辑安装；三者都不成立时调用方回落 ``unknown``。
    """
    try:
        files = [str(p).replace("\\", "/") for p in (dist.files or ())]
        for path in files:
            for marker in _ENGINE_ONLY_PATHS:
                if path == marker or path.startswith(marker):
                    return True
    except Exception:
        pass
    if _is_editable_engine_install(dist):
        return True
    return _declares_engine_repo(dist)


@lru_cache(maxsize=1)
def _installed_version() -> str:
    """本仓引擎分发版本（``pip install -e .`` 下即 pyproject 的 version）。

    非本仓同名分发一律视为不可用，回落 ``unknown``。
    """
    try:
        from importlib.metadata import distribution as _dist
        dist = _dist("grape")
        if not _is_engine_distribution(dist):
            return "unknown"
        return dist.version
    except Exception:
        return "unknown"


def app_version() -> str:
    """RUM 事件上报的版本：发布 tag > 构建号 > 本仓引擎分发版本 > ``unknown``。"""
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
    head = _HEAD_RE.search(html)
    if not (head and _ENV_META_RE.search(head.group(1))):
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