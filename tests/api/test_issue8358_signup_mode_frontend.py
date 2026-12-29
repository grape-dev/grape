import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCALES = ROOT / "src/api/frontend/shell/locales"
APP = ROOT / "src/api/frontend/app/src/views"
SHELL_JS = ROOT / "src/api/frontend/shell/js/app.js"


def _load(lang, name):
    return json.loads((LOCALES / lang / name).read_text(encoding="utf-8"))


def test_signup_mode_locale_keys_and_split_copy():
    for lang in ("zh", "en"):
        app = _load(lang, "app.json")
        for key in (
            "signup_closed_title", "signup_closed_hint",
            "signup_whitelist_title", "signup_whitelist_hint",
            "oauth_error_signup_closed", "oauth_error_email_not_allowed",
            "oauth_error_policy_unavailable", "toast_code_sent_hint",
            "forgot_code_sent_hint", "oauth_associate_closed_hint",
        ):
            assert app["login"].get(key), f"{lang} missing login.{key}"
        for code in ("SIGNUP_CLOSED", "SIGNUP_POLICY_UNAVAILABLE"):
            assert app["error"].get(code), f"{lang} missing error.{code}"
        assert "或所用邮箱" not in app["login"]["oauth_error_signup_closed"]
        assert "or this mailbox" not in app["login"]["oauth_error_signup_closed"].lower()
        hint = app["login"]["toast_code_sent_hint"]
        assert ("登录" in hint and "找回密码" in hint) or (
            "sign in" in hint.lower() and "reset" in hint.lower())
        admin = _load(lang, "admin.json")
        signup_hint = admin["whitelist"]["signup_hint"]
        if lang == "zh":
            assert "白名单非空" in signup_hint and "不生效" in signup_hint
        else:
            assert "non-empty" in signup_hint.lower() and "no effect" in signup_hint.lower()


def test_views_use_shared_signup_mode_and_map_error_codes():
    for name in ("LoginView.vue", "RegisterView.vue", "ForgotView.vue"):
        src = (APP / name).read_text(encoding="utf-8")
        assert "useSignupMode" in src, f"{name} must consume shared signup mode"
        assert "reconcileSignupMode" in src, f"{name} must reconcile signup mode"
    register = (APP / "RegisterView.vue").read_text(encoding="utf-8")
    assert "SIGNUP_CLOSED" in register
    assert "SIGNUP_POLICY_UNAVAILABLE" in register
    assert "signupClosed" in register
    login = (APP / "LoginView.vue").read_text(encoding="utf-8")
    assert "signupClosed" in login
    assert "signup_whitelist_hint" in login
    forgot = (APP / "ForgotView.vue").read_text(encoding="utf-8")
    assert "forgotSignupModeNotice" in forgot
    assert "signup_closed_title" in forgot
    assert "signup_whitelist_title" in forgot
    assert "forgot_code_sent_hint" in forgot
    assert "toast_code_sent" not in forgot
    assert 'id="signupClosedPanel" class="auth-signup-mode-notice" v-if="signupClosed"' in register
    assert "oauth_associate_closed_hint" in register


def test_inline_i18n_pack_carries_signup_notice_copy():
    js = (ROOT / "src/api/frontend/shell/js/i18n.js").read_text(encoding="utf-8")
    for key in ("signup_closed_title", "signup_closed_hint", "signup_whitelist_title", "signup_whitelist_hint"):
        assert key in js, f"inline i18n pack missing {key}"
    for lang in ("zh", "en"):
        app = _load(lang, "app.json")
        for key in ("toast_code_sent_hint", "forgot_code_sent_hint", "oauth_associate_closed_hint",
                    "signup_closed_title", "signup_whitelist_title"):
            assert app["login"][key] in js, f"inline {key} out of sync for {lang}"


def test_admin_exposes_and_renders_effective_signup_mode():
    routes = (ROOT / "src/domains/mgmt/admin/routes.py").read_text(encoding="utf-8")
    assert routes.count('"signup_mode": get_signup_mode()') >= 2
    admin = (APP / "AdminView.vue").read_text(encoding="utf-8")
    assert "signupEffectiveMode" in admin
    assert "whitelist.mode_" in admin
    for lang in ("zh", "en"):
        r = _load(lang, "admin.json")["whitelist"]
        for key in ("current_mode", "mode_open", "mode_whitelist", "mode_closed", "mode_unknown"):
            assert r.get(key), f"{lang} admin whitelist.{key} missing"


def test_register_notice_style_lives_in_shared_auth_css():
    auth_css = (ROOT / "src/api/frontend/app/src/styles/global/auth.css").read_text(encoding="utf-8")
    assert ".auth-signup-mode-notice" in auth_css
    login = (APP / "LoginView.vue").read_text(encoding="utf-8")
    assert ".auth-signup-mode-notice {" not in login


def test_spa_injects_signup_mode_and_old_shell_split():
    spa = (ROOT / "src/api/spa.py").read_text(encoding="utf-8")
    assert "__SIGNUP_MODE__" in spa
    assert "get_signup_mode" in spa
    for html in ("register.html", "index.html"):
        src = (ROOT / "src/api/frontend/shell" / html).read_text(encoding="utf-8")
        assert "__SIGNUP_MODE__" in src, f"{html} must read first-frame signup mode"
    register_html = (ROOT / "src/api/frontend/shell/register.html").read_text(encoding="utf-8")
    assert "#signupModeNotice" not in register_html
    js = SHELL_JS.read_text(encoding="utf-8")
    assert "注册通道关闭，或所用邮箱不在允许注册范围内" not in js
    assert "oauth_error_email_not_allowed" in _load("zh", "app.json")["login"]
