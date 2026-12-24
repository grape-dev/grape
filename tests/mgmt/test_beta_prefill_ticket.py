import time


def _fresh(module):
    import importlib

    return importlib.reload(module)


def test_issue_and_consume_roundtrip():
    from src.domains.mgmt.routes import grape_auth as ga

    ga = _fresh(ga)
    t = ga._issue_beta_prefill_ticket("gitcode", "alice_dev")
    assert t and ga._WL_PROVIDER_KEY_RE.match("gitcode")
    hit = ga._consume_beta_prefill_ticket(t)
    assert hit == ("gitcode", "alice_dev"), f"票据应换回 (provider, username): {hit}"
    assert ga._consume_beta_prefill_ticket(t) is None, "票据必须一次性"


def test_unknown_ticket_is_none():
    from src.domains.mgmt.routes import grape_auth as ga

    ga = _fresh(ga)
    assert ga._consume_beta_prefill_ticket("no-such-ticket") is None
    assert ga._consume_beta_prefill_ticket("") is None


def test_ticket_ttl_expiry(monkeypatch):
    from src.domains.mgmt.routes import grape_auth as ga

    ga = _fresh(ga)
    _now = time.time()
    monkeypatch.setattr(ga._prefill_time, "time", lambda: _now)
    t = ga._issue_beta_prefill_ticket("github", "bob")
    monkeypatch.setattr(ga._prefill_time, "time", lambda: _now + 601)
    assert ga._consume_beta_prefill_ticket(t) is None, "10 分钟 TTL 后票据必须失效"


def test_whitelist_error_code_carries_ticket_not_username():
    import inspect

    from src.domains.mgmt.routes import grape_auth as ga

    src = inspect.getsource(ga)
    assert '_wl_code += ":" + _issue_beta_prefill_ticket(provider, external_login)' in src, (
        "拦截点未签发票据 → 申请页无法自动填充")
    assert 'f"WHITELIST:{provider}:{external_login}"' not in src


def test_prefill_endpoint_exists_and_single_shot():
    from fastapi.testclient import TestClient
    from src.domains.mgmt.routes import grape_auth as ga

    ga = _fresh(ga)
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(ga.router)
    client = TestClient(app)
    t = ga._issue_beta_prefill_ticket("gitcode", "alice_dev")
    r1 = client.get(f"/api/auth/beta-apply/prefill?ticket={t}")
    assert r1.status_code == 200, r1.text
    assert r1.json() == {"platform": "gitcode", "username": "alice_dev"}
    r2 = client.get(f"/api/auth/beta-apply/prefill?ticket={t}")
    assert r2.status_code == 404
    r3 = client.get("/api/auth/beta-apply/prefill?ticket=whatever")
    assert r3.status_code == 404


def test_frontend_whitelist_modal_and_apply_page_use_ticket():
    from pathlib import Path

    app_js = Path("src/api/frontend/shell/js/app.js").read_text(encoding="utf-8")
    assert "prefill_ticket=" in app_js
    assert "'&username=' + _userQ" not in app_js
    assert "_showWhitelistGuidance(parts[1] || 'gitcode', parts[2] || '')" in app_js

    vue = Path("src/api/frontend/app/src/pages/BetaApply.vue").read_text(encoding="utf-8")
    assert "params.get('prefill_ticket')" in vue, "申请页未取票据参数"
    assert "/api/auth/beta-apply/prefill" in vue, "申请页未凭票换预填"
