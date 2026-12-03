"""Issue #5297: beta-apply平台账号存在性校验 + 四平台可选可提交。

Coverage:
- `providers.check_login_exists`: found / not_found (404/410/200+NOT_EXIST) /
  unknown (429/timeout/no existence_url) and login URL encoding;
- `POST /api/settings/beta-apply/check-account`: three-state result + frequency gate;
- `POST /api/settings/beta-apply/submit`: not_found is rejected before forwarding or
  burning the verification code; found/unknown still forward (fail-open);
- frontend interactions (debounce, disabled button, configured filter, error mapping)
  and zh/en locale key parity;
- channel cards declare `existence_url` for gitcode/github/gitee, not huawei.
"""
import json
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parent.parent.parent
LOCALES = SRC_ROOT / "src/api/frontend/shell/locales"
VUE = SRC_ROOT / "src/api/frontend/app/src/pages/BetaApply.vue"
SHELL_APP = SRC_ROOT / "src/api/frontend/shell/js/app.js"
PROVIDERS = SRC_ROOT / "src/domains/mgmt/auth/providers.py"

_VALID_BODY = {
    "accountType": "gitcode",
    "accountName": "alice_dev",
    "email": "alice@example.com",
    "identityType": "student",
    "phone": "",
    "surveyData": {"identity": "student", "education": "本科生", "major": "计算机/软件工程"},
    "reason": "I want to try the agent pipeline",
    "code": "",
}


@pytest.fixture(autouse=True)
def _enable_existence_verify(monkeypatch):
    """#5219 的套件级总开关默认关出网；本文件探测用例需显式打开。"""
    monkeypatch.setenv("GRAPE_WHITELIST_VERIFY", "1")


class _Resp:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


# ===========================================================================
# 1. providers.check_login_exists
# ===========================================================================

def test_check_login_exists_found(monkeypatch):
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    seen = {}

    def _get(url, **kwargs):
        seen["url"] = url
        return _Resp(200, {"login": "alice"})

    monkeypatch.setattr(requests, "get", _get)
    assert check_login_exists("gitcode", "alice")["status"] == "found"
    assert seen["url"].endswith("/users/alice")


def test_check_login_exists_404_and_410_are_not_found(monkeypatch):
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    for status in (404, 410):
        monkeypatch.setattr(requests, "get", lambda *a, _s=status, **k: _Resp(_s, {}))
        assert check_login_exists("github", "ghost")["status"] == "not_found", status


def test_check_login_exists_200_with_not_exist_marker(monkeypatch):
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: _Resp(200, {"message": "NOT_EXIST"}))
    assert check_login_exists("gitee", "ghost")["status"] == "not_found"


def test_check_login_exists_429_is_unknown(monkeypatch):
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(429, {}))
    assert check_login_exists("github", "alice")["status"] == "unknown"


def test_check_login_exists_timeout_is_unknown(monkeypatch):
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    def _boom(*a, **k):
        raise requests.Timeout("slow")

    monkeypatch.setattr(requests, "get", _boom)
    assert check_login_exists("gitcode", "alice")["status"] == "unknown"


def test_check_login_exists_without_endpoint_is_unknown(monkeypatch):
    """华为无匿名端点 → unknown，且根本不发请求（fail-open）。"""
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    def _boom(*a, **k):
        raise AssertionError("huawei has no existence_url; must not probe")

    monkeypatch.setattr(requests, "get", _boom)
    r = check_login_exists("huawei", "alice")
    assert r["status"] == "unknown" and r["reason"] == "no_anonymous_lookup"


def test_check_login_exists_encodes_login(monkeypatch):
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    seen = {}

    def _get(url, **kwargs):
        seen["url"] = url
        return _Resp(200, {"login": "a/b c"})

    monkeypatch.setattr(requests, "get", _get)
    assert check_login_exists("gitcode", "a/b c")["status"] == "found"
    assert "%2F" in seen["url"] and "%20" in seen["url"], seen["url"]


# ===========================================================================
# 2. /check-account endpoint + frequency gate
# ===========================================================================

def _app(monkeypatch, captured, check_result="unknown"):
    import httpx
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import src.kernel.config as kernel_config
    import src.domains.mgmt.auth.providers as providers_mod
    from src.domains.mgmt.auth import email_service as email_service_module
    from src.domains.mgmt.routes import settings as settings_route

    monkeypatch.setattr(kernel_config, "ADMIN_CONSOLE_URL", "http://admin.test", raising=False)
    monkeypatch.setattr(kernel_config, "ADMIN_BETA_APPLY_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(email_service_module, "is_email_configured", lambda: False)
    monkeypatch.setattr(providers_mod, "check_login_exists",
                        lambda provider, login: {
                            "status": check_result,
                            "verified": check_result == "found",
                            "http_status": 0,
                            "reason": "",
                        })

    class _Upstream:
        status_code = 200

        def json(self):
            return {"success": True}

    def _post(url, headers=None, json=None, timeout=None):
        captured.append({"url": url, "json": json})
        return _Upstream()

    monkeypatch.setattr(httpx, "post", _post)
    app = FastAPI()
    app.include_router(settings_route.router)
    return TestClient(app), settings_route


@pytest.fixture(autouse=True)
def _reset_rate_buckets():
    from src.domains.mgmt.routes import settings as settings_route

    settings_route._submit_hits.clear()
    yield
    settings_route._submit_hits.clear()


@pytest.mark.parametrize("result", ["found", "not_found", "unknown"])
def test_check_account_returns_three_states(monkeypatch, result):
    captured = []
    client, _ = _app(monkeypatch, captured, check_result=result)
    r = client.post("/api/settings/beta-apply/check-account",
                    json={"accountType": "gitcode", "accountName": "alice_dev"})
    assert r.status_code == 200, r.text
    assert r.json() == {"status": result, "provider": "gitcode"}
    assert captured == [], "check-account must be read-only and never forward"


def test_check_account_frequency_gate(monkeypatch):
    captured = []
    client, _ = _app(monkeypatch, captured, check_result="found")
    statuses = [
        client.post("/api/settings/beta-apply/check-account",
                    json={"accountType": "gitcode", "accountName": "same_user"}).status_code
        for _ in range(6)
    ]
    assert statuses[:5] == [200] * 5, statuses
    assert statuses[5] == 429, f"6th probe for same account must be rate limited: {statuses}"
    assert captured == []


def test_check_account_uses_independent_ip_bucket(monkeypatch):
    """探测用独立 ``check-ip:`` 桶，打满也不消耗正式提交的 ``ip:`` 配额。"""
    captured = []
    client, _ = _app(monkeypatch, captured, check_result="found")
    statuses = [
        client.post("/api/settings/beta-apply/check-account",
                    json={"accountType": "gitcode", "accountName": f"probe_{i}"}).status_code
        for i in range(21)
    ]
    assert statuses[:20] == [200] * 20, statuses
    assert statuses[20] == 429, f"21st same-IP probe must be rate limited: {statuses}"
    # 探测 IP 桶打满后，正式提交仍应放行（未共享 ip 桶）
    r = client.post("/api/settings/beta-apply/submit", json=dict(_VALID_BODY))
    assert r.status_code == 200, r.text
    assert len(captured) == 1


# ===========================================================================
# 3. submit existence gate (not_found blocks before forwarding / no trace)
# ===========================================================================

def test_submit_not_found_rejected_without_forwarding(monkeypatch):
    captured = []
    client, _ = _app(monkeypatch, captured, check_result="not_found")
    r = client.post("/api/settings/beta-apply/submit", json=dict(_VALID_BODY))
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["code"] == 400
    assert detail["error_code"] == "BETA_APPLY_USERNAME_NOT_FOUND"
    assert captured == [], f"not_found must not be forwarded: {captured}"


def _spy_record(monkeypatch):
    import src.domains.mgmt.auth.beta_apply_email as bae

    calls = []

    def _record(*a, **k):
        calls.append((a, k))
        return True

    monkeypatch.setattr(bae, "record_application", _record)
    return calls


def test_submit_not_found_leaves_no_trace(monkeypatch):
    captured = []
    client, _ = _app(monkeypatch, captured, check_result="not_found")
    calls = _spy_record(monkeypatch)
    r = client.post("/api/settings/beta-apply/submit", json=dict(_VALID_BODY))
    assert r.status_code == 400
    assert calls == [], "rejected username must not write a beta-apply trace"


def test_submit_unknown_fail_open_forwards(monkeypatch):
    captured = []
    client, _ = _app(monkeypatch, captured, check_result="unknown")
    r = client.post("/api/settings/beta-apply/submit", json=dict(_VALID_BODY))
    assert r.status_code == 200, r.text
    assert len(captured) == 1, "unknown must fail open and forward the application"


def test_submit_found_forwards(monkeypatch):
    captured = []
    client, _ = _app(monkeypatch, captured, check_result="found")
    r = client.post("/api/settings/beta-apply/submit", json=dict(_VALID_BODY))
    assert r.status_code == 200, r.text
    assert len(captured) == 1


# ===========================================================================
# 4. frontend interaction + i18n + channel cards
# ===========================================================================

def test_frontend_debounced_probe_and_disabled_state():
    vue = VUE.read_text(encoding="utf-8")
    assert "function scheduleAccountCheck()" in vue
    assert "}, ACCOUNT_CHECK_DEBOUNCE_MS)" in vue, "account probe must debounce ~600ms"
    assert "/api/settings/beta-apply/check-account" in vue
    assert "accountCheckStatus === 'not_found'" in vue
    # 按钮禁用条件必须同时包含 not_found；unknown 不得禁用（fail-open）
    button = vue.split("class=\"beta__submit\"", 1)[0][-400:]
    assert "accountCheckStatus === 'not_found'" in button
    assert "accountCheckStatus === 'unknown'" not in button


def test_frontend_platform_dropdown_filters_unconfigured():
    vue = VUE.read_text(encoding="utf-8")
    assert "p.configured !== false" in vue, "platform dropdown must drop unconfigured channels"


def test_frontend_submit_error_code_mapped():
    vue = VUE.read_text(encoding="utf-8")
    block = vue.split("const _SUBMIT_ERROR_KEYS = {", 1)[1].split("}", 1)[0]
    assert "BETA_APPLY_USERNAME_NOT_FOUND" in block
    assert "err_username_not_found" in block


def test_shell_modal_account_check_parity():
    """主入口 shell 弹窗（openBetaApply）必须与 BetaApply.vue 同等交互。"""
    app = SHELL_APP.read_text(encoding="utf-8")
    assert "/settings/beta-apply/check-account" in app
    assert "}, _BA_ACCOUNT_CHECK_DEBOUNCE_MS)" in app, "shell account probe must debounce ~600ms"
    assert "_baScheduleAccountCheck" in app
    assert "betaAccountHint" in app
    assert "p.configured !== false" in app, "shell platform dropdown must drop unconfigured channels"
    # 探测明确 not_found 时提交前拦截 + 按钮禁用
    assert "_baAccountCheckStatus === 'not_found'" in app
    assert "BETA_APPLY_USERNAME_NOT_FOUND" in app


def test_shell_locale_keys_present_and_synced():
    zh = json.loads((LOCALES / "zh/app.json").read_text(encoding="utf-8"))["login"]
    en = json.loads((LOCALES / "en/app.json").read_text(encoding="utf-8"))["login"]
    for key in ("beta_username_not_found", "beta_account_not_found",
                "beta_account_checking", "beta_account_check_unknown"):
        assert zh.get(key, "").strip(), f"zh missing {key}"
        assert en.get(key, "").strip(), f"en missing {key}"
        assert "<" not in zh[key] and "<" not in en[key], f"{key} must stay plain text"
    assert "{platform}" in zh["beta_account_not_found"]
    assert "{platform}" in en["beta_account_not_found"]
    assert set(zh) == set(en), f"zh/en key sets diverge: {sorted(set(zh) ^ set(en))}"


def test_locale_keys_present_and_synced():
    zh = json.loads((LOCALES / "zh/beta_apply.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en/beta_apply.json").read_text(encoding="utf-8"))
    for key in ("err_account_not_found", "err_username_not_found",
                "account_check_unknown", "account_checking"):
        assert zh.get(key, "").strip(), f"zh missing {key}"
        assert en.get(key, "").strip(), f"en missing {key}"
        assert "<" not in zh[key] and "<" not in en[key], f"{key} must stay plain text"
    assert "{platform}" in zh["err_account_not_found"]
    assert "{platform}" in en["err_account_not_found"]
    assert set(zh) == set(en), f"zh/en key sets diverge: {sorted(set(zh) ^ set(en))}"


def test_channel_cards_declare_existence_url():
    cfg = json.loads((SRC_ROOT / "configs/oauth-providers.json").read_text(encoding="utf-8"))
    for provider in ("gitcode", "github", "gitee"):
        assert cfg[provider].get("existence_url"), f"{provider} needs existence_url"
        assert "{login}" in cfg[provider]["existence_url"]
    assert not cfg["huawei"].get("existence_url"), "huawei has no anonymous endpoint → fail-open"


def test_channel_card_declares_gitcode_org_existence_url():
    """gitcode 的 /users/{login} 对组织名回 404；补 org 端点（PR #2840 审查 B12）。"""
    cfg = json.loads((SRC_ROOT / "configs/oauth-providers.json").read_text(encoding="utf-8-sig"))
    assert cfg["gitcode"].get("org_existence_url") == "https://gitcode.com/api/v5/orgs/{login}"
    assert "{login}" in cfg["gitcode"]["org_existence_url"]


def test_check_account_records_business_metrics(monkeypatch):
    """A13（PR #2840 审查）：探测结果必须进计数器，不能只看日志。"""
    from prometheus_client import CollectorRegistry
    from src.kernel import beta_apply_metrics as M

    reg = CollectorRegistry()
    M.install(reg)
    captured = []
    client, _ = _app(monkeypatch, captured, check_result="not_found")
    assert client.post("/api/settings/beta-apply/check-account",
                       json={"accountType": "gitcode", "accountName": "ghost_user"}).status_code == 200
    assert reg.get_sample_value("grape_beta_apply_check_total", {"result": "not_found"}) == 1.0

    # 参数缺失 → invalid；频率闸拦截 → rate_limited
    assert client.post("/api/settings/beta-apply/check-account",
                       json={"accountType": "", "accountName": ""}).json()["status"] == "unknown"
    assert reg.get_sample_value("grape_beta_apply_check_total", {"result": "invalid"}) == 1.0
    for _ in range(5):
        client.post("/api/settings/beta-apply/check-account",
                    json={"accountType": "gitcode", "accountName": "flood_user"})
    assert client.post("/api/settings/beta-apply/check-account",
                       json={"accountType": "gitcode", "accountName": "flood_user"}).status_code == 429
    assert reg.get_sample_value("grape_beta_apply_check_total", {"result": "rate_limited"}) == 1.0


def test_channel_card_declares_gitee_org_existence_url():
    cfg = json.loads((SRC_ROOT / "configs/oauth-providers.json").read_text(encoding="utf-8"))
    assert cfg["gitee"].get("org_existence_url") == "https://gitee.com/api/v5/orgs/{login}"
    assert "{login}" in cfg["gitee"]["org_existence_url"]


def test_existence_api_forwards_to_single_canonical_implementation():
    """providers 的同名 API 必须转发到 account_existence，禁止再落第二份实现。

    #5219（PR #2713）也在 providers 新增同名函数；两份本地定义自动合并后后定义者
    会静默顶掉前者，且触发 duplicate-defs/F811 门禁。这里断言 providers 暴露的函数
    与唯一实现是同一对象，合并态若带入另一份定义会在此失败。
    """
    from src.domains.mgmt.auth import account_existence, providers

    for name in ("check_login_exists", "existence_url", "mask_login_name",
                 "whitelist_verify_enabled", "whitelist_verify_timeout"):
        assert getattr(providers, name) is getattr(account_existence, name), name


def test_existence_compat_uses_static_reexport_not_shadow_backfill():
    """providers 兼容层必须静态显式 re-export（AGENTS.md §5），不得 globals().update。

    合并态若 #5219（PR #2713）带入本地 ``def check_login_exists``，必须删本地 def 改走
    显式 import；本守卫同时锁住「无本地 def + 无动态回填」，避免后定义静默顶掉前定义。
    """
    src = PROVIDERS.read_text(encoding="utf-8")
    assert "globals().update(" not in src, "compat layer must not shadow-backfill via globals().update"
    assert "def check_login_exists(" not in src, "#2713 local def must be removed on merge"
    assert "from src.domains.mgmt.auth.account_existence import" in src


def test_merged_state_provider_path_stays_single_canonical_behavior(monkeypatch):
    """合并态行为级回归：即使 providers 出现本地副本，公开路径也不得改变探测语义。"""
    import requests
    from src.domains.mgmt.auth import account_existence, providers

    body = {"id": 1, "login": "alice", "bio": "404 not found", "company": "NotFound Inc."}
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, body))
    assert providers.check_login_exists("gitcode", "alice")["status"] == "found"
    assert providers.check_login_exists.__module__ == account_existence.__name__


def test_check_login_exists_200_error_code_name_not_exist(monkeypatch):
    """gitcode 真实标记在 error_code_name/error_message，不能只认 message/error/code。"""
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    monkeypatch.setattr(
        requests, "get",
        lambda *a, **k: _Resp(200, {
            "error_code": 1003,
            "error_code_name": "NOT_EXIST",
            "error_message": "The user does not exist.",
        }),
    )
    assert check_login_exists("gitcode", "ghost")["status"] == "not_found"


@pytest.mark.parametrize("extra", [
    {"bio": "404 not found"},
    {"company": "NotFound Inc."},
    {"description": "no such user stories here"},
])
def test_check_login_exists_200_user_free_text_is_not_not_found(monkeypatch, extra):
    """真实用户对象的自由文本字段含不存在字样时仍是 found（先判身份字段再扫标记）。"""
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    body = {"id": 1, "login": "alice"}
    body.update(extra)
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, body))
    result = check_login_exists("gitcode", "alice")
    assert result["status"] == "found", (extra, result)


def test_check_login_exists_200_only_free_text_is_unknown(monkeypatch):
    """200 无 id/login 也无错误类标记（仅 name）→ unknown fail-open，不误判 not_found。"""
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: _Resp(200, {"name": "alice"}))
    result = check_login_exists("gitcode", "alice")
    assert result["status"] == "unknown", result


def test_gitee_org_namespace_found_via_org_endpoint(monkeypatch):
    """gitee `/users/{org}` 404 但 `/orgs/{org}` 200 → 组织账号仍是 found。"""
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    seen = []

    def _get(url, **kwargs):
        seen.append(url)
        if "/api/v5/users/" in url:
            return _Resp(404, {})
        if "/api/v5/orgs/" in url:
            return _Resp(200, {"login": "mindspore"})
        return _Resp(500, {})

    monkeypatch.setattr(requests, "get", _get)
    assert check_login_exists("gitee", "mindspore")["status"] == "found"
    assert len(seen) == 2 and "/orgs/mindspore" in seen[1]


def test_gitee_user_and_org_both_404_is_not_found(monkeypatch):
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    seen = []

    def _get(url, **kwargs):
        seen.append(url)
        return _Resp(404, {})

    monkeypatch.setattr(requests, "get", _get)
    assert check_login_exists("gitee", "ghost_org")["status"] == "not_found"
    assert len(seen) == 2, "missing user must also probe the org namespace"


def test_gitee_org_probe_transient_failure_is_unknown(monkeypatch):
    """组织补探 429/5xx/超时不得误判不存在（fail-open）。"""
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    def _get(url, **kwargs):
        if "/api/v5/users/" in url:
            return _Resp(404, {})
        return _Resp(429, {})

    monkeypatch.setattr(requests, "get", _get)
    assert check_login_exists("gitee", "mindspore")["status"] == "unknown"


def test_gitee_org_probe_skipped_when_user_endpoint_200(monkeypatch):
    import requests
    from src.domains.mgmt.auth.providers import check_login_exists

    seen = []

    def _get(url, **kwargs):
        seen.append(url)
        return _Resp(200, {"login": "hellokitty"})

    monkeypatch.setattr(requests, "get", _get)
    assert check_login_exists("gitee", "hellokitty")["status"] == "found"
    assert len(seen) == 1, "found user must not trigger a second org probe"


def test_shell_submit_keeps_button_disabled_until_response():
    """提交中探测返回不得重新启用按钮（_baSubmitting 必须参与 busy 判定）。"""
    app = SHELL_APP.read_text(encoding="utf-8")
    assert "_baSubmitting = true" in app
    assert "var busy = _baSubmitting ||" in app
    submitting_block = app.split("_baSubmitting = true", 1)[1]
    assert "_baSubmitting = false" in submitting_block


def test_frontend_probe_has_timeout_fallback():
    """网络挂起时探测必须有超时兜底，不能永久停在 checking 禁用按钮。"""
    vue = VUE.read_text(encoding="utf-8")
    assert "new AbortController()" in vue
    assert "controller.abort(), ACCOUNT_CHECK_TIMEOUT_MS" in vue
    app = SHELL_APP.read_text(encoding="utf-8")
    assert "_baAccountCheckWatchdog" in app
    assert "}, _BA_ACCOUNT_CHECK_TIMEOUT_MS)" in app


def test_shell_watchdog_is_scoped_to_its_own_request():
    """QA CS7-10：陈旧响应不得清掉新请求的看门狗（共享变量必须先比对再清）。

    老实现 `.then` 里无条件 `clearTimeout(_baAccountCheckWatchdog)`：请求 A 慢、
    请求 B 已起时，A 返回会把 B 的 5s 看门狗清掉；若 B 再挂起就永久停在 checking、
    提交按钮一直禁用。修法：看门狗 id 绑到请求闭包（wd），只清自己那份。
    """
    app = SHELL_APP.read_text(encoding="utf-8")
    assert "var wd = setTimeout(function() {" in app
    assert "if (_baAccountCheckWatchdog === wd) { clearTimeout(wd); _baAccountCheckWatchdog = null; }" in app
    # 只允许「新请求开始时清上一轮」，then/catch 里必须比对 wd 再清（旧实现无条件清）
    after_post = app.split("API.post(_BA_ACCOUNT_CHECK_PATH", 1)[1]
    assert "if (_baAccountCheckWatchdog) {" not in after_post, \
        "陈旧响应仍无条件清共享看门狗"


def test_shell_username_placeholder_covers_all_platforms():
    zh = json.loads((LOCALES / "zh/app.json").read_text(encoding="utf-8"))["login"]
    en = json.loads((LOCALES / "en/app.json").read_text(encoding="utf-8"))["login"]
    zh_ph = zh["beta_form_username_placeholder"]
    en_ph = en["beta_form_username_placeholder"]
    assert "GitCode 或 GitHub" not in zh_ph and "GitCode or GitHub" not in en_ph
    assert "平台" in zh_ph and "platform" in en_ph.lower()


def test_frontend_account_check_contract_constants_aligned():
    """Vue 与老壳的探测契约常量必须同名同值（两套运行时无法共享模块，靠契约对齐）。"""
    import re

    vue = VUE.read_text(encoding="utf-8")
    app = SHELL_APP.read_text(encoding="utf-8")

    def _val(src, name):
        m = re.search(rf"{name}\s*=\s*(\d+)", src)
        assert m, f"{name} 未声明"
        return int(m.group(1))

    assert _val(vue, "ACCOUNT_CHECK_DEBOUNCE_MS") == _val(app, "_BA_ACCOUNT_CHECK_DEBOUNCE_MS") == 600
    assert _val(vue, "ACCOUNT_CHECK_TIMEOUT_MS") == _val(app, "_BA_ACCOUNT_CHECK_TIMEOUT_MS") == 5000
    # 端点同路径：Vue 的 fetch 带 /api 前缀，老壳走 API() 自带前缀
    assert "/settings/beta-apply/check-account" in vue
    assert "/settings/beta-apply/check-account" in app
