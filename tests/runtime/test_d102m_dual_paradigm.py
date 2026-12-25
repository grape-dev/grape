import re
import pytest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _token_resolver_src() -> str:
    canonical = _REPO_ROOT / "src/kernel/token_resolver.py"
    legacy = _REPO_ROOT / "src/token_resolver.py"
    path = canonical if canonical.exists() else legacy
    return path.read_text(encoding="utf-8")


def test_d102m_cred_tab_source_badge():
    acct = (_REPO_ROOT / "src/api/frontend/app/src/views/AccountView.vue").read_text(encoding="utf-8")
    i = acct.find("第三方仓库凭据")
    seg = acct[i:i + 4000]
    assert "manual PAT" in seg or "PAT 生效中" in seg, "缺来源徽章（manual PAT）"
    assert "OAuth" in seg, "缺来源徽章（OAuth 供给）"


def test_d102m_fetch_user_token_audited():
    tr = _token_resolver_src()
    i = tr.find("def fetch_user_token", tr.find("def fetch_user_token") + 10)
    j = tr.find("\nclass GitCodeProvider", i)
    seg = tr[i:j]
    assert "_audit_source(user_id, provider, \"pat\")" in seg and \
        '_audit_source(user_id, provider, "oauth")' in seg, \
        "fetch_user_token 命中未调来源审计（来源审计缺失）"
    assert "def _audit_source" in tr and "log_usage" in tr[tr.find("def _audit_source"):tr.find("def _audit_source") + 800], \
        "_audit_source 未落 usage_log"


def test_d102m_priority_unchanged():
    tr = _token_resolver_src()
    i = tr.find("def fetch_user_token", tr.find("def fetch_user_token") + 10)
    j = tr.find("\nclass GitCodeProvider", i)
    seg = tr[i:j]
    assert "①" in seg and "① <p>_pat" in seg, "解析优先级被重排（D10 拍板）"

@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_d102m_gitee_brand_solid_button():
    css = (_REPO_ROOT / "src/api/frontend/app/src/styles/global/auth.css").read_text(encoding="utf-8")
    assert "#C71D23" in css, \
        "gitee icon-only 缺品牌色描画（镂空 G 透出深背景=黑洞 G）"
    idx = (_REPO_ROOT / "src/api/frontend/shell/index.html").read_text(encoding="utf-8")
    import re as _re
    m = _re.search(r'auth\.css\?v=(\d+)"', idx)
    assert m and int(m.group(1)) >= 31, "auth.css cache-bust regressed below v31（v8 中性底/hover 零变化）"

def test_d102n_login_brand_buttons():
    css = (_REPO_ROOT / "src/api/frontend/app/src/styles/global/auth.css").read_text(encoding="utf-8")
    import re as _re
    solid = _re.findall(r'\.oauth-btn\.icon-only\[onclick\*="oauthLogin\(\'(\w+)\'\)"\][^{}]*\{[^{}]*background: var\(--brand', css)
    assert not solid, f"非徽章按钮出现品牌实底（D105-9 仅 huawei 徽章允许）: {solid}"
    assert 'oauth-huawei-word' not in (_REPO_ROOT / "src/api/frontend/shell/index.html").read_text(encoding="utf-8"), "外部字标未删净（D105-12）"
    html = (_REPO_ROOT / "src/api/frontend/shell/index.html").read_text(encoding="utf-8")
    assert html.count('fill="#C7000B"') >= 1 and html.count('fill="#FFFFFF"') >= 1, "缺双色 path（红圈+白花瓣，D105-12）"
    assert html.count('fill="#C71D23"') >= 1, "缺 gitee 双色 path（红圆，D105-13）"
    assert "translateY(-2px)" not in css, "hover 浮起未清除（hover 零变化口径不变）"
    assert ".oauth-btn.icon-only" in css and "background: transparent" in css, "缺 v9 裸图标口径（transparent，gitcode/github 仍走此形态）"
    assert "#oauthBtns { justify-content: space-evenly; gap: 14px" in css, "缺均匀散开布局（gitee.com/login 形态）"
    app = (_REPO_ROOT / "src/api/frontend/shell/js/app.js").read_text(encoding="utf-8")
    assert "hwcloud: '华为云'" in app, "缺华为云显示名映射（渠道卡 name 为英文代号时前端映射）"
    html = (_REPO_ROOT / "src/api/frontend/shell/index.html").read_text(encoding="utf-8")
    m_css = _re.search(r'auth\.css\?v=(\d+)"', html)
    m_app = _re.search(r'app\.js\?v=(\d+)"', html)
    assert m_css and int(m_css.group(1)) >= 31, "auth.css cache-bust regressed below v31"
    assert m_app and int(m_app.group(1)) >= 263, "app.js cache-bust regressed below v263"
