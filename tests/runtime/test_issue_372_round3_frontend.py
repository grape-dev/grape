import json
import os

import pytest


_STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell")


def _read_file(rel_path):
    full = os.path.join(_STATIC_DIR, rel_path)
    with open(full, encoding="utf-8") as f:
        return f.read()


_VIEWS_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "app", "src", "views")


def _read_login_view(name: str) -> str:
    with open(os.path.join(_VIEWS_DIR, name), encoding="utf-8") as f:
        return f.read()


def _read_login_vue():
    with open(os.path.join(_VIEWS_DIR, "LoginView.vue"), encoding="utf-8") as f:
        return f.read()



class TestRenderOAuthButtonsNotHide:

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t3_01_render_oauth_buttons_not_hide_when_no_configured(self):
        source = _read_file("js/app.js")
        assert "function renderOAuthButtons" in source
        idx = source.find("function renderOAuthButtons")
        func_source = source[idx:idx + 1200]
        assert "display = 'none'" not in func_source, \
            "renderOAuthButtons should NOT hide section"
        apply_idx = source.find("function _applyProvidersToDOM")
        assert apply_idx > 0, "D108 split helper _applyProvidersToDOM missing"
        apply_source = source[apply_idx:apply_idx + 1200]
        assert "providers.length === 0" in apply_source, \
            "_applyProvidersToDOM should keep the empty-list branch"
        assert "display = 'none'" not in apply_source, \
            "_applyProvidersToDOM should NOT hide section"
        assert "section.style.display = ''" in apply_source, \
            "empty list must force the section visible (not hide)"

    def test_t3_02_oauth_login_uses_hint_text(self):
        source = _read_file("js/app.js")
        assert "oauth_not_configured_hint" in source, \
            "oauthLogin catch should use oauth_not_configured_hint"



class TestRegisterButtonI18n:

    def test_t3_03_register_btn_sets_data_i18n_to_register_btn(self):
        vue = _read_login_view("RegisterView.vue")
        assert "app.login.register_btn" in vue, "RegisterView should know the register_btn key"
        assert "submitLabelKey" in vue, "label key must be computed from the email-configured state"
        assert "textContent='注册'" not in vue, "no hardcoded Chinese label"

    def test_t3_04_register_btn_uses_i18n(self):
        vue = _read_login_view("RegisterView.vue")
        assert ':data-i18n="submitLabelKey"' in vue, "register button must bind data-i18n dynamically"
        assert "t(submitLabelKey" in vue, "label text must go through the i18n helper"
        assert "textContent='注册'" not in vue, "no hardcoded Chinese label"

    def test_t3_05_countdown_end_not_use_toast_code_resent(self):
        source = _read_file("js/auth.js")
        assert "function startCountdown" in source
        idx = source.find("function startCountdown")
        func_source = source[idx:idx + 600]
        assert "toast_code_resent" not in func_source, \
            "startCountdown should NOT use toast_code_resent as button text after countdown"
        assert "data-i18n" in func_source or "_origI18n" in func_source, \
            "startCountdown should restore original data-i18n after countdown"



class TestAccountBindProviderR74:

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t3_06_bind_provider_checks_configured(self):
        source = _read_file("js/pages/account.js")
        assert "_accountBindProvider" in source
        assert "_oauthConfigured" in source or "configured" in source, \
            "_accountBindProvider should check provider configured status"
        assert "bindPanelToken" in source, \
            "_accountBindProvider should have bindPanelToken for manual token input"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t3_07_bind_provider_configured_true_shows_oauth_tab(self):
        source = _read_file("js/pages/account.js")
        assert "_accountBindProvider" in source
        assert "bindTabOauth" in source, \
            "_accountBindProvider should have bindTabOauth when configured=true"
        assert "bindPanelOauth" in source, \
            "_accountBindProvider should have bindPanelOauth when configured=true"



class TestOauthNotConfiguredHint:

    def test_t3_08_zh_locale_has_hint_with_username_password(self):
        data = json.loads(_read_file("locales/zh/app.json"))
        login = data.get("login", {})
        assert "oauth_not_configured_hint" in login, \
            "zh login.oauth_not_configured_hint missing"
        hint = login["oauth_not_configured_hint"]
        assert "用户名" in hint and "密码" in hint, \
            f"zh hint should mention 用户名+密码, got: {hint}"

    def test_t3_09_en_locale_has_hint_with_username_password(self):
        data = json.loads(_read_file("locales/en/app.json"))
        login = data.get("login", {})
        assert "oauth_not_configured_hint" in login, \
            "en login.oauth_not_configured_hint missing"
        hint = login["oauth_not_configured_hint"]
        assert "username" in hint.lower() and "password" in hint.lower(), \
            f"en hint should mention username + password, got: {hint}"



class TestStartCountdownDataI18nProtection:

    def test_t3_10_countdown_removes_data_i18n_during_countdown(self):
        source = _read_file("js/auth.js")
        assert "function startCountdown" in source
        idx = source.find("function startCountdown")
        func_source = source[idx:idx + 800]
        assert "removeAttribute" in func_source and "data-i18n" in func_source, \
            "startCountdown should removeAttribute('data-i18n') during countdown"

    def test_t3_11_countdown_restores_data_i18n_after_end(self):
        source = _read_file("js/auth.js")
        assert "function startCountdown" in source
        idx = source.find("function startCountdown")
        func_source = source[idx:idx + 800]
        assert "_origI18n" in func_source, \
            "startCountdown should save original data-i18n (_origI18n)"
        assert "setAttribute" in func_source and "data-i18n" in func_source, \
            "startCountdown should setAttribute('data-i18n', _origI18n) after countdown ends"



class TestProviderAlwaysVisible:

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t6_01_account_provider_list_no_configured_filter(self):
        source = _read_file("js/pages/account.js")
        assert "providersData.providers" in source
        assert "filter(function(p) { return p.configured; })" not in source, \
            "account.js should NOT filter providers by configured status"
        assert "providersData.providers || []" in source, \
            "account.js should use all providers without filtering"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t6_02_unconfigured_provider_still_visible(self):
        source = _read_file("js/pages/account.js")
        assert "_oauthConfigured" in source, \
            "_accountBindProvider should check _oauthConfigured for R7.4"
        assert "filter" not in source.split("providersData.providers || []")[1][:100] if "providersData.providers || []" in source else True, \
            "No filter after providers assignment"



class TestBindingGuideAndRenderAllProviders:

    def test_t6_03_binding_guide_no_configured_filter(self):
        source = _read_file("js/app.js")
        assert "_renderBindingGuide" in source
        idx = source.find("function _renderBindingGuide")
        func_source = source[idx:idx + 500]
        assert "filter(function(p) { return p.configured; })" not in func_source, \
            "_renderBindingGuide should NOT filter providers by configured"
        assert "d.providers || []" in func_source, \
            "_renderBindingGuide should use all providers without filtering"

    def test_t6_04_render_oauth_buttons_uses_all_providers(self):
        source = _read_file("js/app.js")
        assert "function renderOAuthButtons" in source
        idx = source.find("function renderOAuthButtons")
        func_source = source[idx:idx + 4000]
        assert "filter(function(p){return p.configured})" not in func_source, \
            "renderOAuthButtons should NOT filter providers by configured"
        assert "providers.map(_mkBtn)" in func_source, \
            "renderOAuthButtons should use providers.map(_mkBtn) (all providers) for rendering"
        assert "providers.length" in func_source, \
            "renderOAuthButtons should check providers.length (not configured.length)"



class TestUnifiedUserMenu:

    def test_t7_01_sidebar_menu_has_feedback_and_help(self):
        source = _read_file("js/app.js")
        assert "_buildUserMenuItems" in source, \
            "should have _buildUserMenuItems unified menu builder"
        assert "openFeedbackDialog" in source, \
            "menu should have feedback entry (openFeedbackDialog)"
        assert "app.openHelp" in source, \
            "menu should have help entry (app.openHelp)"

    def test_t7_02_lobby_menu_has_security_feedback_help(self):
        source = _read_file("js/app.js")
        assert "_loadLobbyUserMenu" in source
        idx = source.find("function _loadLobbyUserMenu")
        func_source = source[idx:idx + 200]
        assert "_buildUserMenuItems(true)" in func_source, \
            "_loadLobbyUserMenu should call _buildUserMenuItems(true)"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t7_03_organizations_page_uses_toolbar_user_dropdown(self):
        source = _read_file("js/pages/organizations.js")
        assert "orgUserDropdown" not in source, \
            "organizations page should not render orgUserDropdown (toolbar has global user dropdown)"
        assert "_toggleTbUserMenu" not in source, \
            "organizations page should not call _toggleTbUserMenu (toolbar already has it)"

    def test_t7_04_toolbar_has_user_dropdown(self):
        source = _read_file("index.html")
        assert "tbUserBtn" in source, \
            "toolbar should have tbUserBtn"
        assert "tbUserMenu" in source, \
            "toolbar should have tbUserMenu dropdown container"
        assert "_toggleTbUserMenu" in source, \
            "tbUserBtn should call _toggleTbUserMenu"

    def test_t7_05_all_menus_use_unified_builder(self):
        source = _read_file("js/app.js")
        idx = source.find("function _buildUserMenuItems")
        func_source = source[idx:idx + 1500]
        assert "openFeedbackDialog" in func_source, \
            "unified menu should have feedback"
        assert "app.openHelp" in func_source, \
            "unified menu should have help"
        assert "app.logout" in func_source, \
            "unified menu should have logout"
        assert "_buildUserMenuItems(true)" in source, \
            "both _loadUserMenu and _loadLobbyUserMenu should call _buildUserMenuItems(true)"

    def test_t7_06_toolbar_no_duplicate_feedback_help(self):
        html = _read_file("index.html")
        assert 'id="tbFeedback"' not in html, \
            "toolbar should not have tbFeedback (moved to user dropdown menu)"
        assert 'class="help-btn"' not in html, \
            "sidebar should not have help-btn (moved to user dropdown menu)"



class TestOrganizationsNoDuplicateUserMenu:

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t3_12_no_duplicate_tbUserMenu_in_organizations(self):
        org_js = _read_file("js/pages/organizations.js")
        assert 'id="tbUserMenu"' not in org_js, \
            "organizations.js should not render tbUserMenu (ID conflict with toolbar)"
        assert 'id="orgUserDropdown"' not in org_js, \
            "organizations.js should not render orgUserDropdown (removed)"

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t3_13_no_toggleTbUserMenu_in_organizations(self):
        org_js = _read_file("js/pages/organizations.js")
        assert "app._toggleTbUserMenu" not in org_js, \
            "organizations.js should not call app._toggleTbUserMenu (toolbar already has it)"
        assert "_showCreateOrgDialog" in org_js, \
            "organizations.js should still have create org button"



class TestRegisterPageNoFlicker:

    def test_t3_14_email_field_initially_hidden(self):
        vue = _read_login_view("RegisterView.vue")
        seg = vue.split('id="emailField"')[1][:160]
        assert 'v-show="emailConfigured && !oauthMode"' in seg, \
            "emailField must be driven by the injected email flag"

    def test_t3_15_step_indicator_initially_hidden(self):
        vue = _read_login_view("RegisterView.vue")
        seg = vue.split('id="stepIndicator"')[1][:120]
        assert 'v-show="showSteps"' in seg, \
            "stepIndicator must be gated on showSteps (email configured, no oauth mode)"

    def test_t3_16_check_email_shows_elements_when_configured(self):
        vue = _read_login_view("RegisterView.vue")
        assert "__EMAIL_CONFIGURED__" in vue, "component reads the server-injected flag"
        assert "const showSteps = computed(() => !oauthMode.value && emailConfigured.value)" in vue, \
            "showSteps must combine oauth mode and the email flag"
        assert 'v-show="emailConfigured && !oauthMode"' in vue, \
            "emailField must show when email_configured is true"

    def test_t3_17_check_email_keeps_hidden_on_failure(self):
        html = _read_file("register.html")
        catch_idx = html.find(".catch(function()")
        if catch_idx > 0:
            catch_block = html[catch_idx:catch_idx + 300]
            assert "emailField').style.display=''" not in catch_block, \
                "catch block should not show emailField (keep hidden on API failure)"

    def test_t3_18_index_forgot_link_initially_hidden(self):
        vue = _read_login_vue()
        assert 'id="forgotLink"' in vue, "forgot link must live in the Vue login card"
        assert 'v-show="emailConfigured"' in vue, \
            "forgot link visibility must be driven by the injected email_configured flag"
        dot_seg = vue.split('id="forgotDot"')[1][:120]
        assert 'v-show="emailConfigured"' in dot_seg, \
            "forgot separator dot must follow the same flag"

    def test_t3_19_index_forgot_link_shown_when_email_configured(self):
        vue = _read_login_vue()
        assert "__EMAIL_CONFIGURED__" in vue, \
            "the component must read the server-injected email flag synchronously"
        assert ".filter((p) => !p.configured)" in vue or "emailConfigured" in vue

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t3_20_account_email_configured_initially_false(self):
        js = _read_file("js/pages/account.js")
        assert "var _emailConfigured = false" in js or \
               "_emailConfigured = false" in js, \
            "_emailConfigured should be initially false (no-email mode default)"

    def test_t3_21_forgot_page_step1_initially_hidden(self):
        vue = _read_login_view("ForgotView.vue")
        seg = vue.split('id="forgotStep1"')[1][:120]
        assert 'v-show="emailConfigured && step === 1"' in seg, \
            "forgotStep1 must stay hidden until email is configured"
        assert 'const step = ref(emailConfigured.value ? 1 : 0)' in vue, \
            "initial step must follow the injected email flag"

    def test_t3_22_forgot_page_shows_form_when_email_configured(self):
        vue = _read_login_view("ForgotView.vue")
        seg = vue.split('id="forgotStep1"')[1][:120]
        assert 'v-show="emailConfigured && step === 1"' in seg, \
            "forgotStep1 must show when email_configured and step=1"

    def test_t3_23_forgot_page_shows_message_when_no_email(self):
        vue = _read_login_view("ForgotView.vue")
        assert "app.login.forgot_email_not_configured" in vue, \
            "ForgotView must carry the not-configured copy"
        seg = vue.split('id="forgotNotConfigured"')[1][:120]
        assert 'v-show="!emailConfigured"' in seg, \
            "not-configured notice must show only when email is absent"

    def test_t3_24_forgot_email_not_configured_i18n_exists(self):
        import json
        for lang in ("zh", "en"):
            path = os.path.join(_STATIC_DIR, "locales", lang, "app.json")
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            assert "login" in data, f"login namespace missing in {lang}"
            assert "forgot_email_not_configured" in data["login"], \
                f"forgot_email_not_configured missing in {lang}/app.json login namespace"
