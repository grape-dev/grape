"""品牌外链（logo 首页 / 帮助文档）的**部署可解析**来源。

## 为什么不能写死官网

私有化部署的服务器通常连不上互联网。前台左上角 logo 原来写死
`href="https://www.grapedev.cn/"`，点一下就是一次注定失败的跨域导航：
浏览器要么停在空白页等 DNS 超时，要么跳到运营商的劫持页。仓库大厅、
登录页 logo、帮助中心三处同一个毛病。

所以外链必须由**部署方**决定，缺省走站内：

| meta key | 空（默认，私有化） | 有值（SaaS / 有官网可跳） |
| --- | --- | --- |
| `brand_home_url` | logo 指向站内首页，不新开标签页 | 按配置外跳 |
| `help_doc_url` | 帮助入口走站内 `/help` | 按配置外跳 |

## 注入方式

服务端把解析结果以 `window.__BRAND_HOME__` / `window.__HELP_DOC_URL__`
注入首帧（和 `__SIGNUP_MODE__` 同一处 head 注入），前台据此决定行为。
`schema_version=1`：这两个全局是「前端已支持」的信号位，老前端忽略它们
也不会崩——只是继续走自己的缺省。

## 失败姿态

读 meta 失败（表未就绪、DSN 异常）一律返回缺省值而不是抛错：
一个品牌链接读不到，绝不能连带把登录页打不开。
"""
from __future__ import annotations

import json

from src.kernel.config import log

BRAND_HOME_META_KEY = "brand_home_url"
HELP_DOC_META_KEY = "help_doc_url"

DEFAULT_HELP_PATH = "/help"

# 站内首页：登录页在 `/`，工作台在 `/`，仓库大厅在 `/`（app 路由）。
# 这里给空串表示「站内」，由前端按当前上下文回到自己的首页——
# 服务端硬塞一个具体路径会在两套前端（shell / vue app）里各有各的偏差。
IN_APP_HOME = ""

_MAX_URL_LEN = 2048


def _read_meta(key: str) -> str:
    try:
        from src.domains.mgmt.user.db import get_meta_value

        return str(get_meta_value(key) or "").strip()
    except Exception as e:  # noqa: BLE001 - 读不到就用缺省，不能影响页面渲染
        log.debug(f"brand links: read meta {key} failed: {e}")
        return ""


def _sanitize_url(raw: str) -> str:
    """只放行 http(s) 与站内绝对路径。

    配置项会被运营同学手填，`javascript:` 之类必须挡在门外——它会被注入到
    页面全局变量里，一旦生效就是前台存储型 XSS。
    """
    url = (raw or "").strip()
    if not url:
        return ""
    if len(url) > _MAX_URL_LEN:
        log.warning(f"brand links: url too long, ignored (len={len(url)})")
        return ""
    low = url.lower()
    if low.startswith("http://") or low.startswith("https://"):
        return url
    if url.startswith("/") and not url.startswith("//"):
        return url
    log.warning(f"brand links: rejected non-http(s) url: {url[:80]}")
    return ""


def brand_home_url() -> str:
    """logo 目标。空串 = 站内首页（私有化缺省）。"""
    return _sanitize_url(_read_meta(BRAND_HOME_META_KEY))


def help_doc_url() -> str:
    """帮助文档目标。空配置 = 站内 /help。"""
    return _sanitize_url(_read_meta(HELP_DOC_META_KEY)) or DEFAULT_HELP_PATH


def brand_links_script() -> str:
    """首帧注入片段。调用方拼进已有的 head 注入脚本里。"""
    return (
        f"window.__BRAND_HOME__={json.dumps(brand_home_url())};"
        f"window.__HELP_DOC_URL__={json.dumps(help_doc_url())};"
        "window.__BRAND_LINKS_SCHEMA__=1;"
    )
