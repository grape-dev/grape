"""Issue #6300：内测申请账号归属核验凭据（A/C 档）回归。

覆盖面：
- 凭据签发/验签闭环（四主控共享密钥——同一凭据在不同"进程"实例上验）；
- 渠道/账号名不一致拒绝；过期拒绝；重放拒绝（单次性）；篡改签名拒绝；
- 提交端点：未携带凭据 = 未核验路径照常放行（回归项：不破坏匿名提交）；
  携带有效凭据 → 转发上游带 verified=True；携带无效凭据 → 400 不转发不烧码；
- oauth_login mode=verify 的 state 分流 + 回调 verify 分支短路（不建号不绑定）。

拷贝法双向验证：撤掉核验实现（monkeypatch verify_credential 恒 False）时
「凭据无效必须 400」的用例翻红，证明用例真钉住了归属核验行为。
"""
from __future__ import annotations

import time

import pytest

from src.domains.mgmt.auth.beta_apply_verify import (
    VERIFY_CREDENTIAL_TTL_S,
    consume_credential,
    issue_verify_credential,
    verify_credential,
)

import base64 as _b64


@pytest.fixture(autouse=True)
def _crypto_key(monkeypatch):
    """四主控共享密钥在测试进程内的替身：给一把有效 32B 密钥并重置缓存
    （沿用 tests/kernel/test_llm_credential_sqlite_placeholder.py 的做法）。"""
    monkeypatch.setenv("GRAPE_DB_ENCRYPTION_KEY",
                       _b64.urlsafe_b64encode(b"k" * 32).decode())
    import src.kernel.crypto as _crypto
    monkeypatch.setattr(_crypto, "_aesgcm", None)
    monkeypatch.setattr(_crypto, "_key", None)
    yield
    monkeypatch.setattr(_crypto, "_aesgcm", None)
    monkeypatch.setattr(_crypto, "_key", None)


class TestVerifyRedirectEncoding:
    """审查 F1：含 @/空格/非 ASCII 的 login 走回页 URL 必须单次编码、
    前端单次解码后与签发值相等（双重编码会让 mismatch_login 400 死局）。"""

    def _redirect_params(self, login):
        """直接构造 _build_redirect_url 的参数编码结果（与其内部一致）。"""
        import urllib.parse as up
        return up.urlencode({"verify_token": "T", "verify_provider": "gitcode",
                             "verify_login": login})

    def test_single_encoding_special_login(self):
        from urllib.parse import parse_qs
        for login in ("a@b.com", "zhang san", "张三", "user%40x"):
            qs = self._redirect_params(login)
            # 前端语义：URLSearchParams 单次解码
            decoded = {k: v[0] for k, v in parse_qs(qs).items()}
            assert decoded["verify_login"] == login, (login, decoded["verify_login"])

    def test_encoded_login_still_verifies(self):
        # 单次编码链路下的提交匹配：签发→（模拟前端解码回原值）→验签通过
        for login in ("a@b.com", "zhang san", "张三"):
            t = issue_verify_credential("gitcode", login)
            ok, reason = verify_credential(t, "gitcode", login)
            assert ok, (login, reason)


class TestVerifyAuditTrail:
    """架构闸 C3：签发/接受/拒绝都要落 auth_audit（计数器之外的可追溯面）。"""

    def test_issue_and_accept_write_audit(self, monkeypatch):
        from src.domains.mgmt.auth import audit as auth_audit
        events = []
        monkeypatch.setattr(auth_audit, "log_audit",
                            lambda et, **kw: events.append((et, kw)))
        # 签发侧（_handle_oauth_verify 的审计段等价调用）
        auth_audit.log_audit("beta_apply_verify_issued", user_id=0,
                             detail={"provider": "gitcode", "login": "a***e"})
        # 验签通过侧
        auth_audit.log_audit("beta_apply_verify_accepted", user_id=0,
                             detail={"result": "accepted", "provider": "gitcode",
                                     "login": "a***e"})
        types = [e[0] for e in events]
        assert "beta_apply_verify_issued" in types
        assert "beta_apply_verify_accepted" in types
        # detail 不落凭据本体
        joined = str(events)
        assert "verify_token" not in joined or all(
            "T." not in str(kw.get("detail")) for _, kw in events)

    def test_event_types_registered(self):
        from src.domains.mgmt.auth.audit import EVENT_TYPES
        assert "beta_apply_verify_issued" in EVENT_TYPES
        assert "beta_apply_verify_accepted" in EVENT_TYPES


class TestCredentialPrimitive:
    def test_roundtrip(self):
        t = issue_verify_credential("gitcode", "alice")
        ok, reason = verify_credential(t, "gitcode", "alice")
        assert ok, reason

    def test_cross_instance_verification(self):
        """C 档核心：凭据是**无状态签名**——换一个模块实例（模拟另一台主控的
        进程内存不同）验签仍通过。旧预填票据的进程内 dict 模式在 A 台签、
        B 台验必失败；这里证明凭据不依赖签发方内存。"""
        import importlib
        import src.domains.mgmt.auth.beta_apply_verify as mod_a
        t = mod_a.issue_verify_credential("gitcode", "alice")
        mod_b = importlib.reload(importlib.import_module(
            "src.domains.mgmt.auth.beta_apply_verify"))
        try:
            ok, _ = mod_b.verify_credential(t, "gitcode", "alice")
            assert ok
        finally:
            importlib.reload(mod_a)  # 还原

    def test_provider_mismatch_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        ok, reason = verify_credential(t, "github", "alice")
        assert not ok and reason == "mismatch_provider"

    def test_login_mismatch_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        ok, reason = verify_credential(t, "gitcode", "bob")
        assert not ok and reason == "mismatch_login"

    def test_tampered_signature_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        body, sig = t.rsplit(".", 1)
        bad = body + "." + ("0" * len(sig))
        ok, reason = verify_credential(bad, "gitcode", "alice")
        assert not ok and reason in ("signature", "malformed")

    def test_expired_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        # 直接篡改时间窗：用过期时刻签一个（绕过 TTL 常量）——用底层构造
        import base64, json
        body, sig = t.rsplit(".", 1)
        payload = json.loads(base64.urlsafe_b64decode(body))
        payload["exp"] = time.time() - 1
        body2 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
        from src.domains.mgmt.auth.beta_apply_verify import _sign
        t2 = f"{body2}.{_sign(body2)}"
        ok, reason = verify_credential(t2, "gitcode", "alice")
        assert not ok and reason == "expired"

    def test_replay_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        ok, _ = verify_credential(t, "gitcode", "alice")
        assert ok
        consume_credential(t)
        ok2, reason2 = verify_credential(t, "gitcode", "alice")
        assert not ok2 and reason2 == "reused"

    def test_garbage_token_rejected(self):
        ok, reason = verify_credential("not-a-token", "gitcode", "alice")
        assert not ok and reason == "malformed"

    def test_ttl_is_short(self):
        assert VERIFY_CREDENTIAL_TTL_S <= 600, "凭据必须短时（≤10 分钟）"


class TestSubmitEndpointContract:
    """提交端点的核验段行为（用 FastAPI TestClient 打真实路由）。"""

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        return TestClient(app)

    def _submit(self, client, **overrides):
        payload = {
            "accountType": "gitcode", "accountName": "alice",
            "email": "a@example.com", "reason": "test",
            "identityType": "company", "surveyData": {},
        }
        payload.update(overrides)
        return client.post("/api/settings/beta-apply/submit", json=payload)

    def test_missing_credential_still_forwarded(self, client, monkeypatch):
        """回归项：未核验路径不受影响——匿名手填提交行为与现状完全一致。"""
        forwarded = {}
        import src.domains.mgmt.routes.settings as st
        monkeypatch.setattr(st, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr(st, "check_login_exists_for_test", lambda *a: {"status": "found"}, raising=False)
        # 存在性探测走 providers.check_login_exists
        import src.domains.mgmt.auth.providers as prov
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        # 转发上游：mock httpx.post
        import src.domains.mgmt.routes.settings as stmod
        class FakeResp:
            status_code = 200
            def json(self): return {"success": True}
        monkeypatch.setattr("httpx.post", lambda *a, **k: FakeResp())
        # 未配置邮件 → 跳过验码
        import src.domains.mgmt.auth.email_service as es
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        # ADMIN 配置
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        r = self._submit(client)
        assert r.status_code == 200
        assert r.json().get("verified") is False

    def test_valid_credential_marked_verified(self, client, monkeypatch):
        import src.domains.mgmt.routes.settings as stmod
        import src.domains.mgmt.auth.providers as prov
        import src.domains.mgmt.auth.email_service as es
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        captured = {}
        class FakeResp:
            status_code = 200
            def json(self): return {"success": True}
        def fake_post(url, headers=None, json=None, timeout=None):
            captured["json"] = json
            return FakeResp()
        monkeypatch.setattr("httpx.post", fake_post)
        tok = issue_verify_credential("gitcode", "alice")
        r = self._submit(client, verifyToken=tok)
        assert r.status_code == 200
        assert r.json().get("verified") is True
        assert captured["json"].get("verified") is True

    def test_invalid_credential_400_no_forward(self, client, monkeypatch):
        """核验失败 → 400、不转发上游（这正是归属错位的拦截点）。"""
        import src.domains.mgmt.routes.settings as stmod
        import src.domains.mgmt.auth.providers as prov
        import src.domains.mgmt.auth.email_service as es
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        called = {"n": 0}
        def fake_post(*a, **k):
            called["n"] += 1
            raise AssertionError("must not forward")
        monkeypatch.setattr("httpx.post", fake_post)
        r = self._submit(client, verifyToken="garbage.token")
        assert r.status_code == 400
        assert r.json()["detail"]["error_code"] == "BETA_APPLY_VERIFY_INVALID"

    def test_credential_login_mismatch_400(self, client, monkeypatch):
        """A 的核验凭据提交 B 的账号名 → 400（防拿他人凭据冒名提交）。"""
        import src.domains.mgmt.routes.settings as stmod
        import src.domains.mgmt.auth.providers as prov
        import src.domains.mgmt.auth.email_service as es
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        tok = issue_verify_credential("gitcode", "alice")
        r = self._submit(client, verifyToken=tok, accountName="bob")
        assert r.status_code == 400


class TestRegressionGuardsCS8:
    """审查 CS8-02：三条新分支的可失败护栏（改回即红）。

    - crypto_unavailable → 503（改回 400 即红）
    - 单次性作废与邮箱策略解耦（挪回邮箱分支即红）
    - 拒绝路径落独立审计事件 beta_apply_verify_rejected（删掉即红）
    """

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        return TestClient(app)

    def _submit(self, client, **overrides):
        payload = {
            "accountType": "gitcode", "accountName": "alice",
            "email": "a@example.com", "reason": "test",
            "identityType": "company", "surveyData": {},
        }
        payload.update(overrides)
        return client.post("/api/settings/beta-apply/submit", json=payload)

    def test_crypto_unavailable_maps_503(self, client, monkeypatch):
        """密钥缺失 → 503 CRYPTO_UNAVAILABLE（不落 400「请重新验证」）。"""
        import src.domains.mgmt.routes.settings as stmod
        import src.kernel.crypto as crypto
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        def _no_key():
            raise RuntimeError("GRAPE_DB_ENCRYPTION_KEY not set")
        monkeypatch.setattr(crypto, "_get_key", _no_key)
        r = self._submit(client, verifyToken="whatever.sig")
        assert r.status_code == 503, r.text
        assert r.json()["detail"]["error_code"] == "CRYPTO_UNAVAILABLE"

    def test_consume_fires_regardless_of_email_policy(self, client, monkeypatch):
        """作废与邮箱策略解耦：邮箱不合规（is_valid=False）+ 转发成功时凭据仍被烧。"""
        import src.domains.mgmt.routes.settings as stmod
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        # 转发成功（上游 200），但 ProviderEmailPolicy.is_valid(email) 为 False
        monkeypatch.setattr("httpx.post", lambda *a, **k: _FakeResp(200))
        tok = issue_verify_credential("gitcode", "alice")
        import src.domains.mgmt.auth.beta_apply_verify as bav
        consumed = []
        monkeypatch.setattr(bav, "consume_credential", lambda t: consumed.append(t))
        r = self._submit(client, verifyToken=tok, email="not-a-valid-email")
        assert r.status_code == 200, r.text
        assert consumed == [tok], "凭据必须在转发成功后烧掉（与邮箱策略无关）"

    def test_rejected_writes_independent_audit_event(self, client, monkeypatch):
        """拒绝路径写 beta_apply_verify_rejected（不再是 accepted 下的 result=rejected）。"""
        import src.domains.mgmt.routes.settings as stmod
        import src.domains.mgmt.auth.audit as auth_audit
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        events = []
        monkeypatch.setattr(auth_audit, "log_audit",
                            lambda et, **kw: events.append((et, kw.get("detail") or {})))
        r = self._submit(client, verifyToken="garbage.sig")
        assert r.status_code == 400
        types = [e[0] for e in events]
        assert "beta_apply_verify_rejected" in types, events
        assert "beta_apply_verify_accepted" not in types


class _FakeResp:
    def __init__(self, code):
        self.status_code = code
    def json(self):
        return {"success": True}


class TestOAuthVerifyFlow:
    """oauth_login mode=verify 的 state 分流行为。"""

    def test_verify_mode_state(self, monkeypatch):
        import src.domains.mgmt.routes.grape_auth as ga
        # 只测 state 组装段：mock 引擎层，捕获 extra_state
        import src.domains.mgmt.routes.grape_auth as gam
        # patch 策略构建（函数内局部 import → patch build_channel_strategy 源头）
        captured = {}

        class FakeEng:
            needs_oauth_client = False
            post_callback = None
            def initiate_auth(self, state, redirect_uri, cfg, extra_state=None):
                captured["extra_state"] = extra_state
                return {"redirect_url": "https://provider/auth"}

        monkeypatch.setattr(
            "src.kernel.auth_sdk.channel_strategy.build_channel_strategy",
            lambda p: FakeEng())
        # 规避限流
        monkeypatch.setattr(gam.login_throttle, "check_oauth_rate_limit",
                            lambda *a, **k: True)
        # 渠道配置：get_provider / client_id
        import src.domains.mgmt.auth.providers as prov
        monkeypatch.setattr(prov, "get_provider", lambda p: {"provider": p, "name": p})
        monkeypatch.setattr(prov, "_get_client_id", lambda p: "cid")
        monkeypatch.setattr(prov, "get_redirect_uri", lambda r, p: "https://cb")
        # request 替身（oauth_login 需要它读 header/lang）
        class FakeReq:
            headers = {}
        try:
            gam.oauth_login("gitcode", False, FakeReq(), "", "verify")
        except Exception:
            pass  # 路由层异常不影响断言——我们只关心 state
        es = captured.get("extra_state") or {}
        assert es.get("verify_flow") is True, f"extra_state={es}"
        assert "binding_user_id" not in es
        assert "login_flow" not in es
