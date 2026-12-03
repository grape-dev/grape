"""Issue #4961: beta-apply application reason becomes mandatory (frontend + server).

Three-state contract:
- empty reason / whitespace-only reason / missing field -> server 400 with
  `{"code": 400, "error_code": "REASON_REQUIRED"}` and nothing forwarded upstream;
- a real reason -> forwarded to the admin console, trimmed (the frontend payload
  is trimmed as well);
- the page blocks an empty reason *before* issuing the request and shows `err_reason`;
- zh/en locale packs drop the "optional" wording on `ph_reason` and carry the same
  `err_reason` key (the page maps the stable error code to that key).
"""
import json
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parent.parent.parent
LOCALES = SRC_ROOT / "src/api/frontend/shell/locales"
VUE = SRC_ROOT / "src/api/frontend/app/src/pages/BetaApply.vue"

_VALID_BODY = {
    "accountType": "gitcode",
    "accountName": "alice_dev",
    "email": "alice@example.com",
    "identityType": "student",
    "phone": "",
    "surveyData": {"identity": "student", "education": "本科生", "major": "计算机/软件工程"},
    "reason": "I want to try the agent pipeline",
}


def _client(monkeypatch, captured):
    """Lightweight app with only the settings router; upstream and gates are stubbed."""
    import httpx
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import src.kernel.config as kernel_config
    import src.domains.mgmt.auth.providers as providers_module
    from src.domains.mgmt.auth import email_service as email_service_module
    from src.domains.mgmt.routes import settings as settings_route

    # Issue #5297：提交前新增账号存在性闸；本文件只测理由必填，统一按 unknown 放行。
    monkeypatch.setattr(providers_module, "check_login_exists", lambda *a, **k: {
        "status": "unknown", "verified": False, "http_status": 0, "reason": ""})
    monkeypatch.setattr(kernel_config, "ADMIN_CONSOLE_URL", "http://admin.test", raising=False)
    monkeypatch.setattr(kernel_config, "ADMIN_BETA_APPLY_API_KEY", "test-key", raising=False)
    # Rate-limit bucket is keyed by client IP; this file only covers input hygiene.
    monkeypatch.setattr(settings_route, "_submit_guard", lambda *a, **k: None)
    # E-mail verification chain is covered by the dedicated #4481 suite.
    monkeypatch.setattr(email_service_module, "is_email_configured", lambda: False)

    class _Resp:
        def json(self):
            return {"success": True}

    def _post(url, headers=None, json=None, timeout=None):
        captured.append({"url": url, "json": json})
        return _Resp()

    monkeypatch.setattr(httpx, "post", _post)
    app = FastAPI()
    app.include_router(settings_route.router)
    return TestClient(app)


def test_empty_reason_rejected_without_forwarding(monkeypatch):
    captured = []
    client = _client(monkeypatch, captured)
    r = client.post("/api/settings/beta-apply/submit", json=dict(_VALID_BODY, reason=""))
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["code"] == 400
    assert detail["error_code"] == "REASON_REQUIRED"
    assert captured == [], f"empty reason must not be forwarded: {captured}"


def test_whitespace_only_reason_rejected(monkeypatch):
    captured = []
    client = _client(monkeypatch, captured)
    r = client.post("/api/settings/beta-apply/submit", json=dict(_VALID_BODY, reason="   \t\n "))
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error_code"] == "REASON_REQUIRED"
    assert captured == [], "whitespace-only reason must not be forwarded"


def test_missing_reason_field_rejected(monkeypatch):
    captured = []
    client = _client(monkeypatch, captured)
    body = dict(_VALID_BODY)
    body.pop("reason", None)
    r = client.post("/api/settings/beta-apply/submit", json=body)
    assert r.status_code == 400, r.text
    assert captured == []


def test_valid_reason_forwarded_trimmed(monkeypatch):
    captured = []
    client = _client(monkeypatch, captured)
    r = client.post("/api/settings/beta-apply/submit",
                    json=dict(_VALID_BODY, reason="  agent pipeline trial  "))
    assert r.status_code == 200, r.text
    assert r.json().get("success") is True, r.text
    assert len(captured) == 1
    forwarded = captured[0]["json"]
    assert forwarded["reason"] == "agent pipeline trial", f"must forward trimmed reason: {forwarded['reason']!r}"
    assert captured[0]["url"].endswith("/api/admin/beta-apply/submit")


def test_frontend_blocks_empty_reason_before_post():
    vue = VUE.read_text(encoding="utf-8")
    submit_src = vue.split("function submitForm()", 1)[1]
    gate = "if (!form.fReason.trim()) return showToast(t('err_reason'))"
    post_call = "fetch('/api/settings/beta-apply/submit'"
    assert gate in submit_src, "submitForm lacks the required-reason gate"
    assert submit_src.index(gate) < submit_src.index(post_call), "reason gate must run before the request"
    assert "reason: form.fReason.trim()," in submit_src, "payload must carry the trimmed reason"
    # Draft restore path is not exempt: the gate runs at submit time only.
    assert "form.fReason.trim()" in submit_src


def test_reason_field_marked_required_in_template():
    vue = VUE.read_text(encoding="utf-8")
    section = vue.split("{{ t('step_reason') }}", 1)[1][:200]
    assert 'class="beta__req"' in section, "reason section needs the existing required marker style"


def test_submit_error_code_mapped_to_existing_locale_keys():
    vue = VUE.read_text(encoding="utf-8")
    block = vue.split("const _SUBMIT_ERROR_KEYS = {", 1)[1].split("}", 1)[0]
    pairs = [line.strip().strip(",").split(":", 1) for line in block.splitlines() if ":" in line]
    pairs = [(k.strip(), v.strip().strip(",").strip("'")) for k, v in pairs]
    assert any(code == "REASON_REQUIRED" for code, _ in pairs), f"REASON_REQUIRED not mapped: {pairs}"
    zh = json.loads((LOCALES / "zh/beta_apply.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en/beta_apply.json").read_text(encoding="utf-8"))
    for _code, key in pairs:
        assert key in zh and key in en, f"mapped key {key!r} missing from a locale pack"


def test_locales_reason_required_and_errors_synced():
    zh = json.loads((LOCALES / "zh/beta_apply.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en/beta_apply.json").read_text(encoding="utf-8"))

    assert "选填" not in zh["ph_reason"], f"zh ph_reason still says optional: {zh['ph_reason']}"
    assert "optional" not in en["ph_reason"].lower(), f"en ph_reason still says optional: {en['ph_reason']}"
    assert "必填" in zh["ph_reason"], f"zh ph_reason must state the field is required: {zh['ph_reason']}"
    assert "required" in en["ph_reason"].lower(), f"en ph_reason must state required: {en['ph_reason']}"
    assert zh["err_reason"].strip() and en["err_reason"].strip()
    # Other optional fields are out of scope for this issue and must stay untouched.
    assert zh["ph_phone_optional"] == "选填"
    assert en["ph_phone_optional"] == "Optional"

    assert set(zh) == set(en), f"zh/en key sets diverge: {sorted(set(zh) ^ set(en))}"


# ===========================================================================
# 第二入口：/static 外壳里的「申请内测」弹窗（登录页 / 账户页 / PAT 弹窗都走它）
# ===========================================================================
SHELL = SRC_ROOT / "src/api/frontend/shell"
APP_JS = SHELL / "js" / "app.js"
INDEX_HTML = SHELL / "index.html"


def _modal_submit_src() -> str:
    src = APP_JS.read_text(encoding="utf-8")
    return src.split("function submitBetaApply()", 1)[1]


def test_modal_blocks_empty_reason_before_post():
    """弹窗（LoginView/AccountView/PatDialog 的入口）同样必须前置拦截。"""
    submit_src = _modal_submit_src()
    gate = "if (!reason) { showToast(I18N.t('app.login.beta_form_reason_required')); return; }"
    assert gate in submit_src, "submitBetaApply lacks the required-reason gate"
    assert submit_src.index(gate) < submit_src.index("API.post('/settings/beta-apply/submit'"), \
        "reason gate must run before the request"
    assert ".value.trim()" in submit_src.split("var reason =", 1)[1][:80], \
        "modal reason must be trimmed before the emptiness check"


def test_modal_reason_field_is_marked_required():
    src = APP_JS.read_text(encoding="utf-8")
    reason_block = src.split('id="betaReason"', 1)[0][-400:]
    assert "beta_form_optional" not in reason_block, \
        f"modal reason header still says optional: {reason_block[-160:]}"
    assert "I18N.t('app.login.beta_form_reason')" in reason_block
    # 星号由模板渲染（词条只留文字）：语言包混入 HTML 会在文本渲染时漏出裸标签
    assert '*</span>' in reason_block, "reason label must render the required marker in the template"
    textarea_line = src.split('id="betaReason"', 1)[1][:200]
    assert "beta_form_reason_placeholder" in textarea_line, \
        "modal reason placeholder must use the required wording key"
    assert "beta_form_optional" not in textarea_line


def test_modal_maps_reason_required_error_code():
    submit_src = _modal_submit_src()
    assert "error_code === 'REASON_REQUIRED'" in submit_src, \
        "modal must map the stable error code instead of the backend Chinese message"


def test_modal_locale_packs_carry_required_wording():
    zh = json.loads((SHELL / "locales/zh/app.json").read_text(encoding="utf-8"))["login"]
    en = json.loads((SHELL / "locales/en/app.json").read_text(encoding="utf-8"))["login"]
    for pack, lang in ((zh, "zh"), (en, "en")):
        assert "选填" not in pack["beta_form_reason"] and "optional" not in pack["beta_form_reason"].lower(), \
            f"{lang} beta_form_reason still optional: {pack['beta_form_reason']!r}"
        assert "required" in pack["beta_form_reason_placeholder"].lower() \
            or "必填" in pack["beta_form_reason_placeholder"], \
            f"{lang} placeholder must state required: {pack['beta_form_reason_placeholder']!r}"
        assert pack["beta_form_reason_required"].strip()
        for key in ("beta_form_reason", "beta_form_reason_placeholder", "beta_form_reason_required"):
            assert "<" not in pack[key], f"{lang} {key} must stay plain text: {pack[key]!r}"
    assert set(zh) == set(en), f"zh/en login key sets diverge: {sorted(set(zh) ^ set(en))}"


def test_shell_app_js_cache_version_bumped():
    """/static/js/app.js 改动必须随批 bump index.html 的 ?v=（UC11 缓存纪律）。"""
    import re

    html = INDEX_HTML.read_text(encoding="utf-8")
    m = re.search(r"app\.js\?v=(\d+)", html)
    assert m, "index.html 缺 /static/js/app.js 引用"
    assert int(m.group(1)) >= 317, f"app.js?v={m.group(1)} 未随本批改动 bump"
