"""品牌外链（logo 首页 / 帮助文档）在私有化部署下的**不外跳**契约。

私有化部署的机器连不上互联网。前台 logo 原来写死 `https://www.grapedev.cn/`，
点一下就是一次注定失败的跨域导航；帮助入口同理。这里钉死三件事：

1. 解析层：没配置就返回站内缺省值，配置了才外跳，`javascript:` 一律拒。
2. 注入层：首帧把结论交给前端（`window.__BRAND_HOME__` / `__HELP_DOC_URL__`）。
3. 源头层：静态页和前端 bundle 里不允许再出现「写死官网」的 href / 文档地址
   —— 改代码的人很容易顺手又把这个链接加回去，用静态断言把它挡住。
"""
from __future__ import annotations

import os
import re

import pytest

from src.api import brand_links


def _stub_meta(monkeypatch, mapping: dict) -> None:
    """把 meta 读口径替换成固定映射；未命中的 key 返回空串。"""
    import src.domains.mgmt.user.db as udb

    monkeypatch.setattr(udb, "get_meta_value",
                        lambda key: str(mapping.get(key) or ""))


# ── 解析层 ────────────────────────────────────────────────────────────


def test_defaults_stay_in_app_when_nothing_configured(monkeypatch):
    """没配置：logo 留在站内，帮助走站内 /help。"""
    _stub_meta(monkeypatch, {})
    assert brand_links.brand_home_url() == brand_links.IN_APP_HOME == ""
    assert brand_links.help_doc_url() == "/help"


def test_configured_urls_are_honoured(monkeypatch):
    """配了外链就按配置跳（SaaS / 有官网可跳的部署）。"""
    _stub_meta(monkeypatch, {
        "brand_home_url": "https://www.grapedev.cn/",
        "help_doc_url": "https://www.grapedev.cn/docs/intro.html",
    })
    assert brand_links.brand_home_url() == "https://www.grapedev.cn/"
    assert brand_links.help_doc_url() == "https://www.grapedev.cn/docs/intro.html"


def test_in_app_path_is_allowed_for_home(monkeypatch):
    """站内绝对路径也是合法配置（不想跳官网、想跳自己的门户）。"""
    _stub_meta(monkeypatch, {"brand_home_url": "/portal"})
    assert brand_links.brand_home_url() == "/portal"


@pytest.mark.parametrize("bad", [
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "//evil.example.com/x",
    "vbscript:msgbox(1)",
])
def test_unsafe_schemes_are_rejected(monkeypatch, bad):
    """配置项会被手填，注入到页面全局前必须挡住脚本类协议。"""
    _stub_meta(monkeypatch, {"brand_home_url": bad, "help_doc_url": bad})
    assert brand_links.brand_home_url() == ""
    # 帮助入口被拒后要回落到站内，而不是留下一个空 href
    assert brand_links.help_doc_url() == "/help"


def test_meta_read_failure_degrades_to_default(monkeypatch):
    """meta 读不到（表未就绪 / DSN 异常）不能把登录页带崩。"""
    import src.domains.mgmt.user.db as udb

    def _boom(_key):
        raise RuntimeError("meta table not ready")

    monkeypatch.setattr(udb, "get_meta_value", _boom)
    assert brand_links.brand_home_url() == ""
    assert brand_links.help_doc_url() == "/help"


def test_script_injects_both_globals(monkeypatch):
    """首帧注入同时给出 home 与 help，且带 schema 版本位。"""
    _stub_meta(monkeypatch, {})
    js = brand_links.brand_links_script()
    assert 'window.__BRAND_HOME__=""' in js
    assert 'window.__HELP_DOC_URL__="/help"' in js
    assert "window.__BRAND_LINKS_SCHEMA__=1" in js


# ── 源头层：不许再写死官网 ──────────────────────────────────────────────

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SHELL = os.path.join(_ROOT, "src", "api", "frontend", "shell")
_SHELL_DIST = os.path.join(_ROOT, "src", "api", "frontend", "shell-dist")
_VUE_APP = os.path.join(_ROOT, "src", "api", "frontend", "app", "src")


def _read(*parts: str) -> str:
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


def test_shell_index_has_no_hardcoded_official_site_link():
    """工作台 / 登录页的 logo 不能再直连官网。"""
    html = _read(_SHELL, "index.html")
    assert 'href="https://www.grapedev.cn/"' not in html
    # 工作台 logo 老老实实指站内，并留了 id 给首帧脚本接管
    assert 'class="wb-brand" id="wbBrand" href="/"' in html


def test_help_doc_url_is_runtime_resolved():
    """帮助入口要吃服务端注入值，缺省站内 /help（源码与构建产物都要改）。

    `shell-dist/` 是 gitignore 的构建产物：CI 上通常不存在，存在时必须与源码
    口径一致（本地跑过 `npm run build`、或部署机直接改了产物的情况都覆盖到）。
    """
    src = _read(_SHELL, "js", "app.js")
    assert "https://www.grapedev.cn/docs/" not in src
    assert "__HELP_DOC_URL__" in src

    dist_path = os.path.join(_SHELL_DIST, "js", "app.js")
    if os.path.isfile(dist_path):
        dist = _read(_SHELL_DIST, "js", "app.js")
        assert "https://www.grapedev.cn/docs/" not in dist, (
            "构建产物还在跳外网文档：重新跑一次 npm run build"
        )
        assert "__HELP_DOC_URL__" in dist


def test_vue_lobby_brand_is_not_hardcoded():
    """仓库大厅（Vue）的品牌链接同样不能写死外链。"""
    vue = _read(_VUE_APP, "views", "ReposView.vue")
    assert not re.search(r'class="lobby-brand"\s+href="https?://', vue)
    assert "__BRAND_HOME__" in vue
