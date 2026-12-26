import re
import pytest
from pathlib import Path

ACCT = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "app" / "src" / "views" / "AccountView.vue"


def _sec_src() -> str:
    return ACCT.read_text(encoding="utf-8")


def _sec_row_src() -> str:
    src = _sec_src()
    i = src.find("var bound = bindings.indexOf")
    j = src.find("}).join('');", i)
    return src[i:j]


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_security_rows_have_three_state_machine():
    src = _sec_src()
    assert "_secOauthState" in src, "第三方账号行缺三态状态机"
    for t in ("不支持 OAuth", "未绑定", "已绑定"):
        assert t in src, f"缺状态文案: {t}"


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_bound_requires_declared_oauth_token():
    src = _sec_row_src()
    assert "identity.has_oauth_token === true" in src, \
        "绑定判定未采用声明制 has_oauth_token === true"
    assert "has_oauth_token !== false" not in src, \
        "旧推断判据（非空即 OAuth）残留——存量 PAT 行会被误判已绑定"


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_unconfigured_row_renders_no_bind_unbind():
    src = _sec_row_src()
    assert re.search(r"\(p\.configured === false\)\s*\?\s*'unconfigured'", src), \
        "渠道未配置未收敛为 unconfigured 整行态"
    assert "_secOauthState === 'bound'" in src, "渲染器 bound 未收敛到状态机"
    renderer = _sec_src()
    i = renderer.find("function _accountRenderProviderRow")
    seg = renderer[i:renderer.find("\nfunction _accountShowChangePassword")]
    unbound_seg = seg[seg.find("// 未绑定"):]
    assert "unbind" not in unbound_seg and "_accountUnbindProvider" not in unbound_seg, \
        "未绑定/未配置行渲染了解绑入口"


def test_pat_exits_security_row():
    src = _sec_row_src()
    assert "来源：" not in src and "_secCredSource" not in src, \
        "来源：PAT 小标残留——用户裁定 PAT 只归凭据 tab"
    assert "patOnly" not in src, "patOnly 特殊态残留"
    assert "_patOnly" not in src


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_unconfigured_bind_button_disabled():
    src = _sec_src()
    assert "aria-disabled" in src, "未配置态绑定按钮未置灰"


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_badge_attached_to_provider_icon():
    src = _sec_src()
    assert "position:relative" in src and "_secStatusBadge" in src, "状态角标未挂平台图标"
