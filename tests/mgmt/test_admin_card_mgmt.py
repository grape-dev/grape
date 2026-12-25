import os
import sys
from pathlib import Path

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")
os.environ.setdefault("OBS_LOG_DB", "0")
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_ROOT = REPO_ROOT / "src"

from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user.db import get_meta_value, set_meta_value


def _admin_client():
    from src.api.main import app
    c = TestClient(app)
    r = c.post("/api/admin/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    c.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
    return c


def _cleanup():
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key IN "
                            "('vcs_providers_config', 'global_bot_testplat_token')")
        db.commit()
    from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache
    invalidate_platform_card_cache()



def test_admin_auth_channels_list_full_card():
    c = _admin_client()
    r = c.get("/api/admin/auth-channels")
    assert r.status_code == 200, r.text
    providers = r.json()["providers"]
    assert providers, "渠道目录为空"
    for p in providers:
        assert "card" in p and isinstance(p["card"], dict), f"{p['provider']} 缺全卡字段"
        assert "client_id" in p
        assert "client_secret_set" in p
        assert "client_secret" not in p["card"], "secret 值不得回读"
    names = {p["provider"] for p in providers}
    assert {"gitcode", "github", "gitee"} <= names


def test_admin_auth_channels_edit_merge():
    c = _admin_client()
    set_meta_value("oauth_gitee_client_secret", "preset-secret")
    try:
        body = {"providers": {"gitcode": {
            "name": "GitCode", "auth_url": "https://gitcode.com/oauth/authorize",
            "token_url": "https://gitcode.com/oauth/token",
            "user_url": "https://gitcode.com/api/v5/user",
            "scope": "all", "id_field": "id", "login_field": "login",
            "pkce_enabled": True,
        }}}
        r = c.put("/api/admin/auth-channels", json=body)
        assert r.status_code == 200, r.text
        r2 = c.get("/api/admin/auth-channels")
        names = {p["provider"] for p in r2.json()["providers"]}
        assert "gitee" in names, "合并式保存挤掉了未提交渠道"
        assert get_meta_value("oauth_gitee_client_secret") == "preset-secret"
    finally:
        set_meta_value("oauth_gitee_client_secret", "")



def test_admin_vcs_platforms_list_full_fields():
    from src.domains.runtime.vcs.platform_card import build_platform_card
    c = _admin_client()
    r = c.get("/api/admin/vcs-platforms")
    assert r.status_code == 200, r.text
    cards = r.json()["cards"]
    for provider, card in cards.items():
        rebuilt = build_platform_card(provider, card)
        assert rebuilt.host == card["host"]
        for f in ("bot_username", "issue_write_form", "branch_create_form",
                  "token_storage_field", "global_bot_meta_key", "brand_color",
                  "legacy_token_symbol", "pat_create_url"):
            assert f in card, f"{provider} 全字段回读缺 {f}"
        assert "bot_token_configured" in card



def test_admin_vcs_platforms_bot_token_channel():
    _cleanup()
    c = _admin_client()
    try:
        card = {"dialect": "github", "host": "testplat.example.com",
                "api_auth": "query_token", "bot_username": "test_bot"}
        r = c.put("/api/admin/vcs-platforms", json={
            "cards": {"testplat": card},
            "bot_tokens": {"testplat": "tok-123"},
        })
        assert r.status_code == 200, r.text
        assert get_meta_value("global_bot_testplat_token") == "tok-123"
        from src.domains.runtime.vcs.platform_card import get_platform_card
        _c = get_platform_card("testplat")
        assert _c is not None and _c.bot_username == "test_bot"
        r2 = c.get("/api/admin/vcs-platforms")
        assert r2.json()["cards"]["testplat"]["bot_token_configured"] is True
        r3 = c.put("/api/admin/vcs-platforms", json={
            "cards": {"testplat": card},
            "bot_tokens": {"nosuch": "x"},
        })
        assert r3.status_code == 400
    finally:
        _cleanup()



def test_admin_card_mgmt_ui_assets():
    html = (SRC_ROOT / "api/static/admin.html").read_text(encoding="utf-8")
    js = (SRC_ROOT / "api/static/js/admin.js").read_text(encoding="utf-8")
    assert "showAuthChannels" in html and "authChannelsView" in html
    assert "showVcsPlatforms" in html and "vcsPlatformsView" in html
    assert 'data-i18n="admin.nav.auth_channels"' in html
    assert 'data-i18n="admin.nav.vcs_platforms"' in html
    assert js.count("_hideCardMgmtViews()") >= 4, "showCfg/showUsers/showWhitelist/switch 未全部互斥"
    assert "_renderCardFields" in js and "_collectCardFields" in js
    for fn in ("showAuthChannels", "viewAuthChannel", "backAuthChannels",
               "saveAuthChannel", "showVcsPlatforms", "viewVcsPlatform",
               "backVcsPlatforms", "saveVcsPlatform"):
        assert f"window.{fn} = {fn}" in js, f"{fn} 未全局暴露"
    for fn in ("loadAuthChannels", "loadVcsPlatforms"):
        assert f"function {fn}" in js
    assert 'id="ac_client_id"' in html and 'id="ac_client_secret"' in html
    assert 'id="vp_bot_token"' in html
    import re as _re
    _m = _re.search(r"admin\.js\?v=(\d{8})-(\d+)", html)
    assert _m, "admin.js 版本号缺失/格式漂移"
    _date, _seq = int(_m.group(1)), int(_m.group(2))
    assert (_date, _seq) >= (20261112, 6), "admin.js 版本号回退/未 bump"


def test_beta_apply_multi_channel_dropdown():
    html = (SRC_ROOT / "api/static/beta-apply.html").read_text(encoding="utf-8")
    assert '<option value="gitcode">GitCode</option>' not in html
    assert '<option value="github">GitHub</option>' not in html
    assert "_loadChannelOptions" in html
    assert "fetch('/api/auth/providers')" in html


def test_admin_detail_tabs_and_per_platform_health():
    html = (SRC_ROOT / "api/static/admin.html").read_text(encoding="utf-8")
    js = (SRC_ROOT / "api/static/js/admin.js").read_text(encoding="utf-8")
    for prefix in ("vp", "ac"):
        assert f'id="{prefix}Tabs"' in html
        for n in (1, 2, 3, 4):
            assert f'id="{prefix}CardF{n}"' in html
    assert "_switchCardTab" in js and "window._switchCardTab" in js
    assert "_CARD_TAB_FIELDS" in js
    assert "CardF1 [data-cardfield]" in js
    import inspect
    from src.domains.mgmt.admin import routes as ar
    src = inspect.getsource(ar.vcs_platforms_list)
    assert "bot_token_health" in src and "checked_at" in src
    assert "tkh_status" not in html and "tkh_platforms" not in html
    assert "col_health" in html
    assert "c.bot_token_health" in js
