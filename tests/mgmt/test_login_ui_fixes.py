import json
import os
import re
from pathlib import Path

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")
os.environ.setdefault("OBS_LOG_DB", "0")
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_ROOT = REPO_ROOT / "src"


def _read(rel):
    return (SRC_ROOT / rel).read_text(encoding="utf-8")



def test_s26_oauth_buttons_dynamic_render():
    html = _read("api/static/index.html")
    m = re.search(r'id="oauthBtns"[^>]*>(.*?)</div>', html, re.S)
    assert m, "oauthBtns 容器定位失败"
    inner = m.group(1)
    assert "<button" not in inner, "静态预置 OAuth 按钮回潮（闪动源）"
    assert "app.oauthLogin('gitcode')" not in inner

    js = _read("api/static/js/app.js")
    lines = js.splitlines()
    for i, line in enumerate(lines):
        if "existingBtns[j].removeAttribute" in line or "existingBtns[j].setAttribute" in line:
            window = "\n".join(lines[max(0, i - 3):i + 1])
            assert ".getAttribute('onclick')" in window, (
                f"existingBtns[j] 裸下标访问回潮（无匹配守卫，孤悬 else 越界 bug 形态）: line {i+1}")
    assert "var needsRender = providers.length !== existingBtns.length" in js
    assert "window.__renderOAuthButtonList(container, providers)" in js, (
        "app.js 应委托共享构建器（oauth-buttons.js）做异步对账重排")
    shared_js = _read("api/static/js/oauth-buttons.js")
    assert "container.innerHTML = providers.map(_mkBtn).join('')" in shared_js, (
        "共享构建器应持有按钮 DOM 模板（D108-b 迁移后断言指向）")
    assert ("dangling" in js.lower() or "孤悬" in js
            or "dangling" in shared_js.lower() or "孤悬" in shared_js)



def test_s27_github_icon_and_brand_color():
    card = json.loads((REPO_ROOT / "configs/platforms/github.json").read_text(encoding="utf-8"))
    assert card.get("brand_color") == "#24292f", f"github 卡品牌色应为 #24292f: {card.get('brand_color')}"

    css = _read("api/static/css/auth.css")
    m = re.search(r"\.oauth-btn\.icon-only\[onclick\*=\"oauthLogin\('github'\)\"\] svg \{([^}]*)\}", css)
    assert m, "github 图标恒白规则缺失"
    assert "color: #fff" in m.group(1) and "!important" in m.group(1), "github 白图标规则需 !important（压过 light 模式）"
    m2 = re.search(r"\.oauth-btn\.icon-only\[onclick\*=\"oauthLogin\('gitee'\)\"\] svg \{([^}]*)\}", css)
    assert m2 and "transparent" in m2.group(1), "gitee 官方双色特例被改坏"
    idx = _read("api/static/index.html")
    m3 = re.search(r"auth\.css\?v=(\d+)", idx)
    assert m3 and int(m3.group(1)) >= 33, "auth.css 版本未 bump"



def test_s28_admin_form_contrast_and_esc_fallback():
    html = _read("api/static/admin.html")
    js = _read("api/static/js/admin.js")

    for fid in ("ac_client_id", "ac_client_secret", "vp_bot_token", "vp_webhook_token"):
        m = re.search(r'id="' + fid + r'"[^>]*style="([^"]*)"', html)
        assert m, f"{fid} 定位失败"
        assert "background:#fff" in m.group(1) and "color:#1d1d1f" in m.group(1), \
            f"{fid} 未钉死白底黑字: {m.group(1)}"
    assert 'style="background:#fff;color:#1d1d1f"' in js

    m = re.search(r"function esc\(s\) \{([\s\S]*?)\n  \}", js)
    assert m, "esc() 定位失败"
    body = m.group(1)
    assert "typeof window.escHtml === 'function'" in body, "esc() 缺全局代理守卫"
    assert "replace(/[&<>\"']/g" in body, "esc() 缺本地兜底转义链"
    assert "&amp;" in body and "&#39;" in body
