import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCALES = ROOT / "src/api/frontend/shell/locales"


def _load(lang, name):
    return json.loads((LOCALES / lang / name).read_text(encoding="utf-8"))


def test_signup_mode_locale_keys_and_split_copy():
    for lang in ("zh", "en"):
        app = _load(lang, "app.json")
        for key in (
            "signup_whitelist_title", "signup_whitelist_hint",
            "oauth_error_signup_closed", "signup_unavailable_hint", "oauth_error_email_not_allowed",
            "oauth_error_policy_unavailable", "toast_code_sent_hint",
            "forgot_code_sent_hint", "oauth_associate_closed_hint",
        ):
            assert app["login"].get(key), f"{lang} missing login.{key}"
        for removed in ("signup_closed_title", "signup_closed_hint"):
            assert removed not in app["login"], f"{lang} removed login.{removed} still present"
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
        for key in ("current_mode", "mode_open", "mode_whitelist", "mode_closed", "mode_unknown"):
            assert admin["whitelist"].get(key), f"{lang} admin whitelist.{key} missing"


def test_inline_i18n_pack_carries_signup_notice_copy():
    js = (ROOT / "src/api/frontend/shell/js/i18n.js").read_text(encoding="utf-8")
    for lang in ("zh", "en"):
        app = _load(lang, "app.json")
        for key in ("toast_code_sent_hint", "forgot_code_sent_hint", "oauth_associate_closed_hint",
                    "signup_unavailable_hint", "signup_whitelist_title",
                    "signup_whitelist_hint", "oauth_error_email_not_allowed",
                    "oauth_error_policy_unavailable"):
            assert app["login"][key] in js, f"inline {key} out of sync for {lang}"
        for code in ("EMAIL_NOT_ALLOWED", "SIGNUP_CLOSED", "SIGNUP_POLICY_UNAVAILABLE"):
            assert app["error"][code] in js, f"inline error.{code} out of sync for {lang}"
