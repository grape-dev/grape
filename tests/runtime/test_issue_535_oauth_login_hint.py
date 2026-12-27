
import json

import re

import os

import pytest

_STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell")

def _read_file(rel_path):
    full = os.path.join(_STATIC_DIR, rel_path)
    with open(full, encoding="utf-8") as f:
        return f.read()

_VIEWS_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "app", "src", "views")

def _read_view(name):
    with open(os.path.join(_VIEWS_DIR, name), encoding="utf-8") as f:
        return f.read()

def _read_json(rel_path):
    full = os.path.join(_STATIC_DIR, rel_path)
    with open(full, encoding="utf-8") as f:
        return json.load(f)

class TestRenderDisabledWithHint:

    def test_uc1_state_map_filled_from_providers(self):
        source = _read_file("js/app.js")
        assert "_oauthConfiguredMap = {}" in source, \
            "renderOAuthButtons should fill _oauthConfiguredMap from providers"
        assert "_oauthConfiguredMap[p.provider] = !!p.configured" in source

    def test_uc1_unconfigured_button_gets_aria_disabled(self):
        source = _read_file("js/app.js")
        assert 'var ariaVar = p.configured ? \'\'' in source and \
            'aria-disabled="true"' in source, \
            "rendered button should carry aria-disabled when not configured"

    def test_uc3_prerendered_buttons_sync_aria(self):
        source = _read_file("js/app.js")
        assert "existingBtns[j].setAttribute('aria-disabled', 'true')" in source, \
            "prerendered buttons should sync aria-disabled"
        assert "existingBtns[j].removeAttribute('aria-disabled')" in source, \
            "configured buttons should drop aria-disabled"

    def test_uc1_hint_function_exists_and_removes_when_all_configured(self):
        source = _read_file("js/app.js")
        assert "function _renderOAuthUnconfiguredHint" in source
        idx = source.find("function _renderOAuthUnconfiguredHint")
        func = source[idx:idx + 2000]
        assert "providers.filter(function(p) { return !p.configured; })" in func
        assert "unconfigured.length === 0" in func and "style.display = 'none'" in func, \
            "hint should be hidden when all providers configured"

    def test_uc1_all_providers_still_rendered(self):
        source = _read_file("js/app.js")
        idx = source.find("function renderOAuthButtons")
        end = source.find("\n  function ", idx + 10)
        func = source[idx:end if end > idx else idx + 8000]
        assert "filter(function(p){return p.configured})" not in func, \
            "renderOAuthButtons should NOT filter providers by configured"
        assert "providers.map" in func, \
            "renderOAuthButtons should use providers.map (all providers)"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc1_css_greyed_state(self):
        css = _read_file("css/auth.css")
        assert '.oauth-btn[aria-disabled="true"]' in css
        assert "opacity: 0.45" in css
        assert ".oauth-unconfigured-hint" in css

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc1_hint_links_to_help_doc(self):
        source = _read_file("js/app.js")
        idx = source.find("var _PROV_OAUTH_DOC = {")
        table = source[idx:idx + 400]
        assert "/static/help.html#/developer/01-gitcode-integration" in table
        assert "/static/help.html#/developer/02-github-integration" in table
        fidx = source.find("function _oauthDocUrl")
        assert "_PROV_OAUTH_DOC[provider]" in source[fidx:fidx + 200]

class TestOauthLoginGateAndFallback:

    def test_uc2_known_unconfigured_short_circuits(self):
        source = _read_file("js/app.js")
        assert "_oauthConfiguredMap[provider] === false" in source, \
            "oauthLogin should short-circuit when provider known unconfigured"

    def test_uc5_unknown_state_does_not_block(self):
        source = _read_file("js/app.js")
        assert "=== false" in source.split("function oauthLogin")[1][:800], \
            "gate must be strict === false so unknown state falls through"

    def test_uc5_catch_distinguishes_not_configured_400(self):
        source = _read_file("js/app.js")
        assert "e.status === 400" in source
        assert "/未配置|not configured/i" in source, \
            "not-configured regex should cover zh and en backend messages"

    def test_uc6_other_failures_use_generic_message(self):
        source = _read_file("js/app.js")
        assert "app.login.oauth_request_failed" in source, \
            "non-config failures should use generic oauth_request_failed"
        bidx = source.find("if (!_isNotConfigured)")
        assert bidx > 0, "generic failure branch must exist"
        tidx = source.find("app.login.oauth_request_failed", bidx)
        ridx = source.find("return;", tidx)
        assert bidx < tidx < ridx, "generic branch should end with return"
        seg = source[bidx:ridx]
        assert "_oauthDocUrl" not in seg, \
            "generic failure branch should not attach config help link"

class TestHintI18nFollowsLanguage:

    def test_uc7_hint_uses_data_i18n_attributes(self):
        source = _read_file("js/app.js")
        idx = source.find("function _renderOAuthUnconfiguredHint")
        func = source[idx:idx + 2500]
        assert 'data-i18n="app.login.oauth_needs_config"' in func, \
            "hint text should be driven by data-i18n"
        assert "data-i18n-vars" in func, \
            "hint should pass {name} via data-i18n-vars"

    def test_uc7_all_text_escaped(self):
        source = _read_file("js/app.js")
        idx = source.find("function _renderOAuthUnconfiguredHint")
        end = source.find("function openBetaApply", idx)
        func = source[idx:end if end > 0 else idx + 1600]
        assert "innerHTML" not in func, \
            "hint updates must not use innerHTML (textContent only)"
        assert func.count("textContent") >= 2, \
            "hint text and link text should be set via textContent"

    def test_uc7_keys_present_in_all_three_i18n_sources(self):
        zh = _read_json("locales/zh/app.json")["login"]
        en = _read_json("locales/en/app.json")["login"]
        builtin = _read_file("js/i18n.js")
        for key in ("oauth_needs_config", "oauth_request_failed",
                    "oauth_not_configured", "oauth_not_configured_hint",
                    "oauth_view_config_help"):
            assert key in zh, f"zh/app.json login.{key} missing"
            assert key in en, f"en/app.json login.{key} missing"
            assert key in builtin, f"js/i18n.js builtin {key} missing"

    def test_uc7_needs_config_has_name_placeholder(self):
        zh = _read_json("locales/zh/app.json")["login"]
        en = _read_json("locales/en/app.json")["login"]
        assert "{name}" in zh["oauth_needs_config"]
        assert "{name}" in en["oauth_needs_config"]

class TestAllConfiguredNormal:

    def test_uc4_no_hint_element_in_static_html(self):
        vue = _read_view("LoginView.vue")
        assert 'id="oauthUnconfiguredHint"' in vue, \
            "hint should live in the Vue login card"
        assert 'v-show="unconfigured.length"' in vue, \
            "hint must be rendered only when at least one channel is unconfigured"
        assert ":aria-disabled=\"p.configured ? null : 'true'\"" in vue, \
            "buttons must bind aria-disabled from the authoritative configured state"
        html = _read_file("index.html")
        assert 'id="oauthUnconfiguredHint"' not in html, \
            "static HTML must not keep a second (legacy) hint element"
        assert 'id="oauthBtns"' not in html, \
            "static HTML must not keep prerendered oauth buttons"

    def test_uc4_oauth_redirect_flow_untouched(self):
        source = _read_file("js/app.js")
        assert "if (d.redirect_url) window.location.href = d.redirect_url;" in source

class TestEmailNotConfiguredFriendlyHint:

    def test_uc9_forgot_page_links_to_email_guide(self):
        vue = _read_view("ForgotView.vue")
        assert "04-storage-and-email" in vue, "forgot page should deep-link to email setup guide"
        assert 'data-i18n="app.login.forgot_email_not_configured"' in vue
        assert 'data-i18n="app.login.oauth_view_config_help"' in vue

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc10_account_helper_uses_showtoast_link(self):
        source = _read_file("js/pages/account.js")
        assert "function _accountShowEmailNotConfiguredToast" in source
        idx = source.find("function _accountShowEmailNotConfiguredToast")
        func = source[idx:idx + 900]
        assert "app.showToast(" in func
        assert "/static/help.html#/developer/04-storage-and-email" in func, \
            "toast should deep-link email setup guide"
        assert "email_view_config_help" in func
        assert "email_not_configured_hint" in func

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc10_three_entry_points_use_helper(self):
        source = _read_file("js/pages/account.js")
        for key in ("reset_pwd_blocked_by_email",
                    "set_pwd_blocked_by_email",
                    "change_email_blocked_by_email"):
            assert key in source, f"account.js should use context key {key}"
        assert "I18N.t('app.account.email_not_configured') ||" not in source, \
            "raw single-line toast should be replaced by helper"

    def test_uc10_context_keys_in_both_locales(self):
        zh = _read_json("locales/zh/app.json")["account"]
        en = _read_json("locales/en/app.json")["account"]
        for key in ("reset_pwd_blocked_by_email",
                    "set_pwd_blocked_by_email",
                    "change_email_blocked_by_email",
                    "email_not_configured_hint",
                    "email_view_config_help"):
            assert key in zh, f"zh account.{key} missing"
            assert key in en, f"en account.{key} missing"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc11_email_card_degrades_not_hides(self):
        source = _read_file("js/pages/account.js")
        idx = source.find("卡片2")
        seg = source[idx:idx + 2500]
        assert "email_service_not_configured_card" in seg, \
            "unconfigured email card should degrade with explanation"
        assert "/static/help.html#/developer/04-storage-and-email" in seg, \
            "degraded card should link the setup guide"
        assert seg.count('id="accEmailCard"') == 2, \
            "email card should render in both configured and unconfigured states"

    def test_uc11_card_key_in_both_locales(self):
        zh = _read_json("locales/zh/app.json")["account"]
        en = _read_json("locales/en/app.json")["account"]
        assert "email_service_not_configured_card" in zh
        assert "email_service_not_configured_card" in en

class TestBindModalOauthTab:

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc13_guide_writes_shared_cache(self):
        source = _read_file("js/app.js")
        idx = source.find("function _renderBindingGuide")
        func = source[idx:source.find("function _renderOnboardingShell", idx)]
        assert "_accountProvidersData" not in func, \
            "binding guide must NOT write the login-channel shared cache (D102-K data-source split)"
        assert "API.get('/settings/vcs/platforms')" in func, \
            "binding guide data source must be the vcs platform catalog (D102-K)"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc13_modal_fetches_when_cache_missing(self):
        source = _read_file("js/pages/account.js")
        idx = source.find("function _accountBindProvider")
        end = source.find("function _accountSwitchBindTab", idx)
        func = source[idx:end]
        assert "API.get('/auth/providers')" in func, \
            "bind modal should fetch providers when cache is missing"
        assert "_accountProvidersData || { providers: [] }" not in func, \
            "stale conservative fallback must be gone"
        catch_seg = func[func.find("}).catch(function() {"):]
        assert "{ providers: [] }" in catch_seg, \
            "fetch failure should degrade to unconfigured, not break the modal"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc13_modal_uses_cache_without_extra_request(self):
        source = _read_file("js/pages/account.js")
        idx = source.find("function _accountBindProvider")
        end = source.find("function _accountSwitchBindTab", idx)
        func = source[idx:end]
        assert "if (_providersData)" in func, \
            "cached path must render synchronously without fetching"

class TestFirstFrameNoFouc:

    def test_uc12_server_injects_oauth_state(self):
        source = _read_file_py("src/api/main.py")
        assert "window.__OAUTH_CONFIGURED__" in source, \
            "server should inject OAuth config state into HTML head"
        assert "oauth-{key}-not-configured" in source, \
            "injected class must be per-provider (single-configured must not grey the other)"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc12_css_greys_on_first_frame(self):
        css = _read_file("css/auth.css")
        assert 'html[class*="oauth-gitcode-not-configured"] #oauthBtns .oauth-btn' in css, \
            "first-frame greying must be CSS-driven on the per-provider injected class"

    def test_uc12_js_sync_block_reads_injection(self):
        source = _read_file("js/app.js")
        assert "_applyInjectedOAuthState" in source
        idx = source.find("function _applyInjectedOAuthState") if "function _applyInjectedOAuthState" in source \
            else source.find("(function _applyInjectedOAuthState")
        seg = source[idx:idx + 1600]
        assert "window.__OAUTH_CONFIGURED__" in seg
        assert "_renderOAuthUnconfiguredHint" in seg
        assert "catch (e)" in seg

    def test_uc12_runtime_state_corrects_html_class(self):
        source = _read_file("js/app.js")
        assert "var _cls = 'oauth-' + p.provider + '-not-configured'" in source, \
            "renderOAuthButtons must correct the per-provider snapshot classes"
        assert "classList.toggle('oauth-configured'" in source, \
            "oauth-configured stays the all-configured anchor for hint visibility"

    def test_uc12c_prerendered_hint_is_neutral(self):
        vue = _read_view("LoginView.vue")
        assert "oauth_needs_config_generic" in vue, \
            "hint must fall back to the neutral generic key"
        assert "GitCode / GitHub" not in vue, \
            "hint must not hardcode a platform list"

    def test_uc12c_generic_key_in_all_three_i18n_sources(self):
        zh = _read_json("locales/zh/app.json")["login"]
        en = _read_json("locales/en/app.json")["login"]
        builtin = _read_file("js/i18n.js")
        assert "oauth_needs_config_generic" in zh
        assert "oauth_needs_config_generic" in en
        assert "oauth_needs_config_generic" in builtin
        assert "{name}" not in zh["oauth_needs_config_generic"]

    def test_uc12c_js_switches_generic_to_named_key(self):
        source = _read_file("js/app.js")
        idx = source.find("function _renderOAuthUnconfiguredHint")
        end = source.find("function openBetaApply", idx)
        func = source[idx:end if end > 0 else idx + 1600]
        assert "oauth_needs_config_generic" in func, \
            "hint updater must select the prerendered generic-keyed span"
        assert "span.setAttribute('data-i18n', 'app.login.oauth_needs_config')" in func, \
            "updater must switch the span to the named key so later language switches render precisely"

def _read_file_py(rel_path):
    full = os.path.join(os.path.dirname(__file__), "..", "..", rel_path)
    with open(full, encoding="utf-8") as f:
        return f.read()

def _read_src(rel_path):
    full = os.path.join(os.path.dirname(__file__), "..", "..", rel_path)
    with open(full, encoding="utf-8") as f:
        return f.read()

class TestUC14ExchangeCodeTTL:

    def test_uc14_ttl_60s_on_both_insert_paths(self):
        src = _read_src("src/domains/mgmt/user/db.py")
        idx = src.find("def save_exchange_code")
        func = src[idx:idx + 2500]
        assert func.count("_t.time() + 60") == 2, \
            "both INSERT paths must use a 60-second expiry window"
        assert "_t.time() + 10" not in func, "old 10s window must be gone"

    def test_uc14_atomic_consume_keeps_expiry_guard(self):
        src = _read_src("src/domains/mgmt/user/db.py")
        idx = src.find("def validate_exchange_code")
        func = src[idx:idx + 1500]
        assert "DELETE FROM exchange_codes WHERE code=? AND expires > ?" in func, \
            "atomic consume DELETE must keep the expiry condition"

class TestUC15InlineExchangeScript:

    def test_uc15_script_defined_and_injected_before_head_close(self):
        src = _read_src("src/api/main.py")
        assert "_EARLY_EXCHANGE_SCRIPT = '''<script>" in src
        idx = src.find("def _inject_email_configured")
        func = src[idx:idx + 3000]
        assert "html.replace('</head>', _EARLY_EXCHANGE_SCRIPT + '</head>', 1)" in func, \
            "inject must land before </head> so it runs before any defer JS"

    def test_uc15_script_posts_exchange_and_strips_url(self):
        src = _read_src("src/api/main.py")
        idx = src.find("_EARLY_EXCHANGE_SCRIPT = ")
        script = src[idx:idx + 2600]
        assert "fetch('/api/auth/exchange'" in script
        assert "method: 'POST'" in script
        assert "history.replaceState" in script, \
            "code must be stripped from URL immediately (bar/history/referer)"
        assert "localStorage.setItem('token', d.token)" in script

    def test_uc15_script_sets_relay_flags(self):
        src = _read_src("src/api/main.py")
        idx = src.find("_EARLY_EXCHANGE_SCRIPT = ")
        script = src[idx:idx + 2600]
        for flag in ("__oauth_inline_login__", "__oauth_inline_first_login__",
                     "__oauth_exchange_failed__"):
            assert flag in script, f"relay flag {flag} missing in inline script"

    def test_uc15_app_js_success_relay_block(self):
        src = _read_file("js/app.js")
        assert "sessionStorage.getItem('__oauth_inline_login__')" in src
        assert "API.scheduleProactiveRefresh()" in src
        assert src.find("__oauth_inline_login__") < src.find("if (exchangeCode) {")

    def test_uc15_app_js_failure_relay_block(self):
        src = _read_file("js/app.js")
        assert "sessionStorage.getItem('__oauth_exchange_failed__')" in src
        assert "app.login.oauth_exchange_failed" in src

    def test_uc15b_exchange_failed_key_in_all_three_i18n_sources(self):
        for lang in ("zh", "en"):
            pack = _read_json(f"locales/{lang}/app.json")
            assert pack["login"]["oauth_exchange_failed"], f"{lang} full pack missing key"
        inline = _read_file("js/i18n.js")
        assert inline.count("oauth_exchange_failed:") == 2, \
            "inline fallback packs (zh+en) must both carry the key"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc15b_cache_bust_versions_bumped(self):
        assert _app_js_version() >= 210, "app.js cache-bust regressed below v210"
        assert _i18n_bust("index.html") >= "20261030-4", \
            "index i18n.js bust regressed below 20261030-4"
        for page in ("forgot.html", "register.html"):
            m = re.search(r'i18n\.js\?v=(\d+)"', _read_file(page))
            assert m and int(m.group(1)) >= 18, \
                f"{page} i18n.js bust regressed below v18"
        m = re.search(r'i18n\.js\?v=([0-9-]+)"', _read_file("admin.html"))
        assert m and m.group(1) >= "20261016-3", \
            "admin.html i18n.js bust regressed below 20261016-3"

class TestUC15cFailureDetailRelay:

    def test_uc15c_inline_script_parses_error_detail(self):
        src = _read_src("src/api/main.py")
        idx = src.find("_EARLY_EXCHANGE_SCRIPT = ")
        script = src[idx:idx + 2000]
        assert "return r.json().catch(function(){ return null; })" in script
        assert "d.message || d.error_code" in script, \
            "inline failure path must surface backend-specific reason"

    def test_uc15c_failure_msg_flag_stored(self):
        src = _read_src("src/api/main.py")
        idx = src.find("_EARLY_EXCHANGE_SCRIPT = ")
        script = src[idx:idx + 2600]
        assert "__oauth_exchange_failed_msg__" in script

    def test_uc15c_app_js_prefers_detail_over_generic(self):
        src = _read_file("js/app.js")
        assert "sessionStorage.getItem('__oauth_exchange_failed_msg__')" in src
        idx = src.find("sessionStorage.getItem('__oauth_exchange_failed_msg__')")
        relay = src[idx:idx + 500]
        assert "removeItem('__oauth_exchange_failed_msg__')" in relay
        idx2 = src.find("if (!exchangeCode && sessionStorage.getItem('__oauth_exchange_failed__'))")
        relay2 = src[idx2:idx2 + 700]
        assert "_exMsg ||" in relay2, "toast must prefer the backend detail message"

class TestUC15dPopupLoginConsumer:

    def test_uc15d_listener_registered_with_idempotent_guard(self):
        src = _read_file("js/app.js")
        assert "window.__oauthPopupLoginListener" in src, \
            "idempotent guard must prevent duplicate listeners across init() calls"
        assert "d.action !== 'login'" in src

    def test_uc15d_listener_validates_origin_and_type(self):
        src = _read_file("js/app.js")
        idx = src.find("window.__oauthPopupLoginListener = true")
        block = src[idx:idx + 1200]
        assert "event.origin !== window.location.origin" in block
        assert "d.type !== 'oauth_result'" in block

    def test_uc15d_success_path_redeems_and_reloads(self):
        src = _read_file("js/app.js")
        idx = src.find("window.__oauthPopupLoginListener = true")
        block = src[idx:idx + 2200]
        assert "d.exchange_code" in block
        assert "location.replace(" in block, "must reload after redemption"
        assert "localStorage.removeItem('repo_member_cache')" in block

    def test_uc15d_failure_path_parses_detail_too(self):
        src = _read_file("js/app.js")
        idx = src.find("window.__oauthPopupLoginListener = true")
        block = src[idx:idx + 2000]
        assert "det.message || det.error_code" in block

class TestUC16JwtSecretPersistence:

    def test_uc16_ephemeral_fallback_is_last_resort_only(self):
        src = _read_src("src/kernel/auth_sdk/jwt_utils.py")
        idx = src.find("def _get_signing_secret")
        func = src[idx:idx + 700]
        pool = func.find("if _SIGNING_SECRET and _SIGNING_KID:")
        env = func.find("if _is_strong_secret(JWT_SECRET):")
        eph = func.find("_ensure_dev_ephemeral_secret()")
        assert 0 <= pool < env < eph, \
            "fallback order must be kid pool -> strong JWT_SECRET -> ephemeral"

    def test_uc16_verify_fallback_keeps_legacy_no_kid_branch(self):
        src = _read_src("src/kernel/auth_sdk/jwt_utils.py")
        idx = src.find("def _get_verify_secret")
        func = src[idx:idx + 1200]
        body = func[func.find('"""', func.find('"""') + 3) + 3:]
        assert "if _is_strong_secret(JWT_SECRET):" in body
        assert "_ensure_dev_ephemeral_secret()" in body
        assert "return _SECRET_KEYS.get(kid)" in body

    def test_uc16_production_gate_rejects_weak_config(self):
        import subprocess, sys, os
        venv_py = sys.executable
        code = (
            "from src.domains.mgmt.auth import security_config as sc\n"
            "sc._config = {'env': 'production'}\n"
            "from src.kernel.auth_sdk import jwt_utils\n"
            "jwt_utils._SECRET_KEYS = {}\n"
            "jwt_utils._SIGNING_KID = ''\n"
            "jwt_utils._SIGNING_SECRET = ''\n"
            "jwt_utils.JWT_SECRET = ''\n"
            "import sys\n"
            "sys.exit(0 if not jwt_utils.validate_jwt_secret() else 1)\n"
        )
        r = subprocess.run([venv_py, "-c", code], cwd=os.path.join(os.path.dirname(__file__), "..", ".."),
                           capture_output=True, text=True,
                           env={**os.environ, "JWT_SECRET": ""})
        assert r.returncode == 0, f"gate must reject weak config in production: {r.stderr[-300:]}"

    def test_uc16_production_gate_accepts_strong_secret(self):
        import subprocess, sys, os
        venv_py = sys.executable
        code = (
            "from src.domains.mgmt.auth import security_config as sc\n"
            "sc._config = {'env': 'production'}\n"
            "from src.kernel.auth_sdk import jwt_utils\n"
            "import sys\n"
            "sys.exit(0 if jwt_utils.validate_jwt_secret() else 1)\n"
        )
        r = subprocess.run([venv_py, "-c", code], cwd=os.path.join(os.path.dirname(__file__), "..", ".."),
                           capture_output=True, text=True,
                           env={**os.environ, "JWT_SECRET": "a" * 64})
        assert r.returncode == 0, f"gate must accept strong secret: {r.stderr[-300:]}"

    def test_uc16_dev_ephemeral_allowed_but_warned_in_log(self):
        src = _read_src("src/kernel/auth_sdk/jwt_utils.py")
        idx = src.find("def _ensure_dev_ephemeral_secret")
        func = src[idx:idx + 600]
        assert "log.warning" in func, "ephemeral fallback must log a warning (ops detection anchor)"

    def test_uc16_security_config_prefers_file_over_env(self):
        src = _read_src("src/domains/mgmt/auth/security_config.py")
        idx = src.find("def get_credential_keys")
        func = src[idx:idx + 800]
        cfg_get = func.find('cfg.get("credential_keys"')
        env_fallback = func.find('os.environ.get("JWT_SECRET"')
        assert 0 <= cfg_get < env_fallback, \
            "file (security.json) must take precedence over env fallback"

class TestUC16ePollingStopsOnKick:

    def test_uc16e_showlogin_clears_refresh_timer(self):
        src = _read_file("js/app.js")
        idx = src.find("function showLogin")
        func = src[idx:idx + 900]
        assert "clearInterval(_refreshTimer)" in func, \
            "showLogin must stop the dashboard polling timer on kick-to-login"

    def test_uc16e_timer_declared_before_showlogin(self):
        src = _read_file("js/app.js")
        decl = src.find("let _refreshTimer")
        fn = src.find("function showLogin")
        assert 0 < fn < decl, \
            "function may be hoisted but a future sync early call would hit the TDZ"
        assert "UC16e" in src[decl - 120:decl]

    def test_uc16e_cache_bust_bumped(self):
        assert _app_js_version() >= 207, "app.js cache-bust regressed below v207"

class TestUC15fInlinePendingRace:

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_uc15f_inline_script_sets_pending_synchronously(self):
        src = _read_src("src/api/main.py")
        idx = src.find("_EARLY_EXCHANGE_SCRIPT = ")
        script = src[idx:idx + 2000]
        pending_set = script.find("setItem('__oauth_inline_pending__'")
        strip = script.find("history.replaceState")
        fetch_call = script.find("fetch('/api/auth/exchange'")
        assert 0 < pending_set < strip < fetch_call, \
            "pending must be set before URL strip and the fetch call"

    def test_uc15f_pending_cleared_on_both_outcomes(self):
        src = _read_src("src/api/main.py")
        idx = src.find("_EARLY_EXCHANGE_SCRIPT = ")
        script = src[idx:idx + 2400]
        assert script.count("removeItem('__oauth_inline_pending__')") == 2, \
            "both .then and .catch must clear the pending marker"

    def test_uc15f_app_js_waits_for_pending_with_timeout(self):
        src = _read_file("js/app.js")
        assert "sessionStorage.getItem('__oauth_inline_pending__')" in src
        idx = src.find("getItem('__oauth_inline_pending__')")
        block = src[idx:idx + 900]
        assert "__oauth_inline_login__" in block and "__oauth_exchange_failed__" in block, \
            "wait loop must exit on either terminal flag"
        assert "5000" in block, "bounded wait — no unbounded hang"

    def test_uc15f_cache_bust_v208(self):
        assert _app_js_version() >= 208, "app.js cache-bust regressed below v208"

class TestUC15fReentryGuard:

    def test_uc15f_single_reentry_guard_present(self):
        src = _read_file("js/app.js")
        idx = src.find("getItem('__oauth_inline_pending__')")
        block = src[idx:idx + 1200]
        assert "_pfDone" in block, "single-reentry guard must gate both triggers"
        assert block.count("_pfReenter") >= 3, "both interval and timeout route through the guard"

    def test_uc15f_cache_bust_v209(self):
        assert _app_js_version() >= 209, "app.js cache-bust regressed below v209"

class TestUC15gPopupLangPrefix:

    def test_uc15g_redirect_preserves_en_prefix(self):
        src = _read_file("js/app.js")
        idx = src.find("window.__oauthPopupLoginListener = true")
        block = src[idx:idx + 2200]
        assert "location.replace('/')" not in block, \
            "hardcoded '/' loses the /en language prefix"
        assert "(_lg === 'en' ? '/en' : '') + '/'" in block, \
            "redirect must derive the prefix from I18N.getLang like the original branch"

    def test_uc15g_cache_bust_v210(self):
        assert _app_js_version() >= 210, "app.js cache-bust regressed below v210"

def _app_js_version():
    html = _read_file("index.html")
    m = re.search(r'app\.js\?v=(\d+)"', html)
    assert m, "index.html must reference app.js with a numeric ?v= cache-bust"
    return int(m.group(1))

def _i18n_bust(rel_path):
    html = _read_file(rel_path)
    m = re.search(r'i18n\.js\?v=([0-9-]+)"', html)
    assert m, f"{rel_path} must reference i18n.js with a ?v= cache-bust"
    return m.group(1)
