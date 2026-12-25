import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key

UID = 98702
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))



class TestA2AFallbackCardDriven:

    def _fallback_check(self):
        from src.domains.runtime.routes.webhook import _a2a_repo_fallback_check
        return _a2a_repo_fallback_check

    def _mock_reachable(self, monkeypatch, info=None):
        monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token",
                            lambda self, rk: "tok-s115")
        monkeypatch.setattr("src.domains.runtime.vcs.api_client.VcsApiClient.get_repo_info",
                            lambda self: info if info is not None else {})

    def test_gitee_repo_reaches_probe(self, monkeypatch):
        self._mock_reachable(monkeypatch)
        assert self._fallback_check()("gitee:owner/repo") == "ok"

    def test_gitlab_repo_reaches_probe(self, monkeypatch):
        self._mock_reachable(monkeypatch)
        assert self._fallback_check()("gitlab:owner/repo") == "ok"

    def test_gitee_repo_not_found_verdict(self, monkeypatch):
        self._mock_reachable(monkeypatch, {"error": "HTTP 404", "status_code": 404})
        assert self._fallback_check()("gitee:owner/repo") == "not_found"

    def test_gitcode_github_unchanged(self, monkeypatch):
        self._mock_reachable(monkeypatch)
        assert self._fallback_check()("gitcode:owner/repo") == "ok"
        assert self._fallback_check()("github:owner/repo") == "ok"

    def test_unknown_platform_still_unsupported(self, monkeypatch):
        self._mock_reachable(monkeypatch)
        assert self._fallback_check()("nosuchplatform:owner/repo") == "unsupported"

    def test_empty_owner_still_unsupported(self, monkeypatch):
        self._mock_reachable(monkeypatch)
        assert self._fallback_check()("gitcode:") == "unsupported"



@pytest.fixture
def _tpl_client(monkeypatch):
    from src.api.deps import require_org_member
    app.dependency_overrides[require_org_member] = lambda: {
        "id": UID, "username": "tpl_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "login_provider": "gitcode",
        "session_key": "s1", "repo_key": "gitcode:o/hello"}
    monkeypatch.setattr("src.domains.mgmt.routes.templates._find_template",
                        lambda tid: {"template": {"id": tid, "source": "git",
                                                  "source_repo": "gitcode:src/tpl",
                                                  "default_repo_name": "tpl-repo"},
                                     "scene_id": ""})
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


class TestTemplateProviderCardDriven:

    def test_explicit_gitee_uses_gitee_token(self, monkeypatch, _tpl_client):
        seen = {}
        monkeypatch.setattr("src.domains.mgmt.routes.templates.get_user_token_for",
                            lambda username, user_id=0, provider="": (
                                seen.__setitem__("provider", provider), f"{provider}_tok")[1])
        r = _tpl_client.post("/api/project-templates/create",
                             json={"template_id": "t1", "provider": "gitee"})
        assert seen.get("provider") == "gitee", \
            "显式 gitee 必须走 gitee token 链（白名单卡点已收口）"

    def test_unknown_provider_falls_to_auto(self, monkeypatch, _tpl_client):
        seen = {}
        monkeypatch.setattr("src.domains.mgmt.routes.templates.get_user_token_for",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应走显式链")))
        import src.domains.mgmt.routes.repos as _repos_mod
        def _auto(username, login_provider="", user_id=0):
            seen["auto"] = True
            return "gitcode", "auto_tok"
        monkeypatch.setattr(_repos_mod, "_get_user_provider_and_token", _auto)
        r = _tpl_client.post("/api/project-templates/create",
                             json={"template_id": "t1", "provider": "nosuchplatform"})
        assert seen.get("auto") is True, "未知平台应回落自动选择分支（不 500、不按显式走）"

    def test_gitcode_explicit_unchanged(self, monkeypatch, _tpl_client):
        seen = {}
        monkeypatch.setattr("src.domains.mgmt.routes.templates.get_user_token_for",
                            lambda username, user_id=0, provider="": (
                                seen.__setitem__("provider", provider), f"{provider}_tok")[1])
        r = _tpl_client.post("/api/project-templates/create",
                             json={"template_id": "t1", "provider": "gitcode"})
        assert seen.get("provider") == "gitcode"



class TestNoBinaryProviderGate:

    def test_webhook_a2a_no_binary_gate(self):
        src = open(os.path.join(REPO_ROOT, "src/domains/runtime/routes/webhook.py"),
                   encoding="utf-8").read()
        m = re.search(r"def _a2a_repo_fallback_check.*?(?=\ndef )", src, re.S)
        assert m, "函数定位失败"
        assert 'not in ("gitcode", "github")' not in m.group(0), \
            "A2A fallback 判定回潮为二元分叉（应为 get_platform_card 卡派生）"
        assert "get_platform_card" in m.group(0), \
            "A2A fallback 判定必须走卡派生"

    def test_templates_no_binary_gate(self):
        src = open(os.path.join(REPO_ROOT, "src/domains/mgmt/routes/templates.py"),
                   encoding="utf-8").read()
        assert 'body.provider in ("gitcode", "github")' not in src, \
            "templates provider 白名单回潮为二元分叉（应为卡在册判定）"



class TestAdminVerifyTokenCardDriven:

    def _admin_client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import require_admin
        app.dependency_overrides[require_admin] = lambda: {
            "id": 1, "username": "admin", "token_type": "admin"}
        return TestClient(app, raise_server_exceptions=False)

    @pytest.fixture(autouse=True)
    def _clear_admin_override(self):
        yield
        from src.api.main import app
        app.dependency_overrides.clear()

    def _patch_verify(self, monkeypatch, fn):
        import src.domains.mgmt.admin.config_store as _cs_mod
        monkeypatch.setattr(_cs_mod, "verify_token", fn)

    def test_gitee_token_verification_accepted(self, monkeypatch):
        seen = {}
        self._patch_verify(monkeypatch,
                           lambda provider, token: seen.__setitem__("provider", provider)
                           or {"login": "u@g", "name": "n"})
        c = self._admin_client()
        r = c.post("/api/admin/config/verify-token",
                   json={"provider": "gitee", "token": "tok-x"})
        assert seen.get("provider") == "gitee", \
            "gitee（卡在册）必须进入 verify_token 链（下游已卡驱动，白名单是唯一卡点）"
        assert r.status_code == 200 and r.json().get("ok") is True

    def test_gitcode_github_unchanged(self, monkeypatch):
        self._patch_verify(monkeypatch, lambda provider, token: {"login": "u", "name": "n"})
        c = self._admin_client()
        for prov in ("gitcode", "github"):
            r = c.post("/api/admin/config/verify-token",
                       json={"provider": prov, "token": "t"})
            assert r.status_code == 200 and r.json().get("ok") is True, prov

    def test_unknown_provider_still_rejected(self, monkeypatch):
        c = self._admin_client()
        r = c.post("/api/admin/config/verify-token",
                   json={"provider": "nosuchplatform", "token": "t"})
        assert r.status_code == 400
        assert r.json()["detail"].get("error_code") == "INVALID_PROVIDER"

    def test_empty_token_still_rejected(self, monkeypatch):
        c = self._admin_client()
        r = c.post("/api/admin/config/verify-token",
                   json={"provider": "gitee", "token": ""})
        assert r.status_code == 400
        assert r.json()["detail"].get("error_code") == "TOKEN_REQUIRED"

    def test_admin_routes_no_binary_gate(self):
        src = open(os.path.join(REPO_ROOT, "src/domains/mgmt/admin/routes.py"),
                   encoding="utf-8").read()
        m = re.search(r"def verify_platform_token.*?(?=\n@router|\ndef )", src, re.S)
        assert m, "verify_platform_token 函数定位失败"
        body = m.group(0)
        assert 'not in ("gitcode", "github")' not in body, \
            "admin verify-token 白名单回潮为二元分叉（应为卡派生判定）"
        assert "get_platform_card" in body, "verify-token 判定必须走卡派生"
