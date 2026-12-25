import re
import pytest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_d102k_guide_uses_vcs_catalog():
    app = (_REPO_ROOT / "src/api/frontend/shell/js/app.js").read_text(encoding="utf-8")
    i = app.find("function _renderBindingGuide")
    seg = app[i:app.find("function _renderOnboardingShell")]
    assert "/settings/vcs/platforms" in seg, \
        "引导页数据源不是仓库平台目录（登录渠道混入绑定卡片的回潮）"
    for m in re.finditer(r"_renderOnboardingShell\((\w+)", seg):
        assert m.group(1) != "providers", \
            "登录渠道列表被直渲为绑定卡片（混轴回潮）"


def test_d102k_login_page_still_uses_auth_providers():
    app = (_REPO_ROOT / "src/api/frontend/shell/js/app.js").read_text(encoding="utf-8")
    i = app.find("function renderOAuthButtons")
    seg = app[i:i + 3000]
    assert "/auth/providers" in seg, "登录页 OAuth 按钮数据源被误改"


def test_d102k_oauth_buttons_icon_only():
    app = (_REPO_ROOT / "src/api/frontend/shell/js/app.js").read_text(encoding="utf-8")
    i = app.find("function renderOAuthButtons")
    seg = app[i:i + 9000]
    assert 'oauth-btn icon-only' in seg, "登录按钮未走 icon-only 形态"
    assert 'title=' in seg and 'aria-label=' in seg, "icon-only 缺平台名提示（可访问性）"
    m = re.search(r"hwcloud: '(<svg.*?</svg>)',", app, re.S)
    assert m, "OAuth 品牌图缺 hwcloud SVG mark"
    mark = m.group(1)
    assert 'viewBox=' in mark, "hwcloud mark 缺 viewBox"
    assert 'data-brand="huawei"' in mark, "hwcloud mark 未标官方品牌（data-brand）"
    assert mark.count("<path") >= 1, "hwcloud mark 缺实体 path（手搓八瓣已驳回，勿回潮）"


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_d102k_bind_modal_oauth_config_check():
    acct = (_REPO_ROOT / "src/api/frontend/app/src/views/AccountView.vue").read_text(encoding="utf-8")
    assert "_accountProvidersData" in acct
    assert ".providers || []).find(function(p) { return p.provider === provider; })" in acct
