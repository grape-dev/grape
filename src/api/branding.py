"""站点品牌（白标）——私有化部署替换产品名与标识。

平台以「××公司 AI 研发平台」形态交付时，标题、Logo、标签图标都要换成客户
自己的，但这些值目前写死在 shell 静态页里，部署侧只能改源码。这里把它们变成
三个环境变量，并在渲染 shell HTML 时做替换，保证首屏（JS 执行前）就是对的：

- ``GRAPE_SITE_NAME``：站点名称，默认 ``Grape``；
- ``GRAPE_SITE_TAGLINE``：副标题，默认 ``AI Native DevOps``，设为空串可隐藏；
- ``GRAPE_SITE_LOGO_URL``：Logo 图片地址，默认 ``/static/img/grape-logo.jpg``；
- ``GRAPE_SITE_FAVICON_URL``：标签图标地址，默认 ``/static/favicon-32.png``。

值为默认时不做任何替换，避免影响现有快照与 e2e。
"""
from __future__ import annotations

import html as _html
import json
import os
import re

DEFAULT_SITE_NAME = "Grape"
DEFAULT_TAGLINE = "AI Native DevOps"
DEFAULT_LOGO_URL = "/static/img/grape-logo.jpg"
DEFAULT_FAVICON_URL = "/static/favicon-32.png"

_TITLE_RE = re.compile(r"<title>[^<]*</title>", re.IGNORECASE)
_ICON_RE = re.compile(
    r'(<link[^>]*rel="(?:icon|apple-touch-icon)"[^>]*href=")([^"]*)(")', re.IGNORECASE)
_LOGO_IMG_RE = re.compile(r'(<img[^>]*class="[^"]*\bsq\b[^"]*"[^>]*src=")([^"]*)(")', re.IGNORECASE)
_H1_BRAND_RE = re.compile(r"<h1>\s*Grape\s*</h1>")
_TAGLINE_RE = re.compile(r'(<div class="tagline">)[^<]*(</div>)')
_WB_BRAND_RE = re.compile(r"<b>\s*Grape\s*</b>\s*<span>[^<]*</span>")


def _env(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip()


def site_name() -> str:
    return _env("GRAPE_SITE_NAME", DEFAULT_SITE_NAME) or DEFAULT_SITE_NAME


def site_tagline() -> str:
    return _env("GRAPE_SITE_TAGLINE", DEFAULT_TAGLINE)


def site_logo_url() -> str:
    return _env("GRAPE_SITE_LOGO_URL", DEFAULT_LOGO_URL) or DEFAULT_LOGO_URL


def site_favicon_url() -> str:
    return _env("GRAPE_SITE_FAVICON_URL", DEFAULT_FAVICON_URL) or DEFAULT_FAVICON_URL


def branding() -> dict:
    return {
        "name": site_name(),
        "tagline": site_tagline(),
        "logo": site_logo_url(),
        "favicon": site_favicon_url(),
    }


def is_default() -> bool:
    return (site_name() == DEFAULT_SITE_NAME
            and site_tagline() == DEFAULT_TAGLINE
            and site_logo_url() == DEFAULT_LOGO_URL
            and site_favicon_url() == DEFAULT_FAVICON_URL)


def apply_branding(page: str) -> str:
    """把 shell HTML 里的产品名/Logo/图标替换成本部署的品牌（幂等）。"""
    if is_default():
        return page

    name = _html.escape(site_name())
    tagline = site_tagline()
    tagline_html = _html.escape(tagline)
    logo = _html.escape(site_logo_url(), quote=True)
    favicon = _html.escape(site_favicon_url(), quote=True)

    title = f"{name} — {tagline_html}" if tagline else name
    page = _TITLE_RE.sub(f"<title>{title}</title>", page, count=1)

    page = _ICON_RE.sub(lambda m: f"{m.group(1)}{favicon}{m.group(3)}", page)
    page = _LOGO_IMG_RE.sub(lambda m: f"{m.group(1)}{logo}{m.group(3)}", page)
    page = _H1_BRAND_RE.sub(f"<h1>{name}</h1>", page)
    if tagline:
        page = _TAGLINE_RE.sub(lambda m: f"{m.group(1)}{tagline_html}{m.group(2)}", page)
        page = _WB_BRAND_RE.sub(f"<b>{name}</b> <span>{tagline_html.upper()}</span>", page)

    inject = ("<script>window.__BRANDING__="
              + json.dumps(branding(), ensure_ascii=False)
              + ";</script>")
    if "window.__BRANDING__" not in page:
        page = page.replace("</head>", inject + "</head>", 1)
    return page
