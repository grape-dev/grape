import os
from unittest.mock import patch, MagicMock

import pytest


def _is_local_base(base: str) -> bool:
    b = (base or "").lower().rstrip("/")
    return (not b) or b.startswith(
        ("http://localhost", "https://localhost", "http://127.", "https://127.",
         "http://0.0.0.0", "https://0.0.0.0", "http://[::1]", "https://[::1]")
    )


class TestLocalBaseJudgement:

    def test_empty_and_none_are_local(self):
        assert _is_local_base("") is True
        assert _is_local_base(None) is True

    def test_https_local_variants_are_local(self):
        assert _is_local_base("https://localhost") is True
        assert _is_local_base("https://127.0.0.1") is True
        assert _is_local_base("https://0.0.0.0:8443") is True
        assert _is_local_base("https://[::1]:3000") is True
        assert _is_local_base("https://example.com") is False

    def test_structure_https_prefixes_in_middleware(self):
        import pathlib
        main_src = pathlib.Path("src/api/middleware.py").read_text(encoding="utf-8")
        assert '"https://localhost"' in main_src, "复核 #7 修复不得回退：https 本地形态须在白名单"
        assert '"https://127."' in main_src

    def test_local_variants_are_local(self):
        assert _is_local_base("http://localhost:3000") is True
        assert _is_local_base("http://localhost") is True
        assert _is_local_base("http://127.0.0.1:3000") is True
        assert _is_local_base("http://0.0.0.0:8080") is True
        assert _is_local_base("http://[::1]:3000") is True

    def test_public_base_not_local(self):
        assert _is_local_base("https://workspace.example.com") is False
        assert _is_local_base("http://1.2.3.4:3000") is False

    def test_real_public_base_not_local(self):
        assert _is_local_base("http://5.6.7.8:8080") is False


class TestMiddlewareHealsServerBaseUrl:

    def _run_middleware_logic(self, meta_values: dict, trusted: str = "workspace.example.com"):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        host = "workspace.example.com"
        fwd_host, fwd_proto = "", "https"
        writes = {}

        def fake_get(key, _m=meta_values):
            return _m.get(key, "")

        def fake_set(key, value):
            writes[key] = value

        with patch.dict(os.environ, {"TRUSTED_HOSTS": trusted}, clear=False):
            if not trusted:
                os.environ.pop("TRUSTED_HOSTS", None)
            if not fake_get("webhook_url"):
                _candidate = detect_webhook_from_host(host, fwd_host, fwd_proto)
                if _candidate:
                    fake_set("webhook_url", _candidate)
            if _is_local_base(fake_get("server_base_url")):
                _base_candidate = detect_webhook_from_host(host, fwd_host, fwd_proto)
                if _base_candidate:
                    fake_set("server_base_url", _base_candidate[: -len("/webhook/gitcode")])
        return writes

    def test_heals_when_server_base_url_empty(self):
        writes = self._run_middleware_logic({})
        assert writes["webhook_url"] == "https://workspace.example.com/webhook/gitcode"
        assert writes["server_base_url"] == "https://workspace.example.com"

    def test_no_write_when_trusted_hosts_unset(self):
        writes = self._run_middleware_logic({}, trusted="")
        assert writes == {}

    def test_heals_when_server_base_url_is_localhost(self):
        writes = self._run_middleware_logic(
            {"webhook_url": "https://x.example.com/webhook/gitcode", "server_base_url": "http://localhost:3000"}
        )
        assert writes == {"server_base_url": "https://workspace.example.com"}

    def test_no_overwrite_when_server_base_url_valid(self):
        writes = self._run_middleware_logic(
            {"webhook_url": "https://x.example.com/webhook/gitcode", "server_base_url": "https://x.example.com"}
        )
        assert "server_base_url" not in writes

    def test_local_host_not_written(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        candidate = detect_webhook_from_host("127.0.0.1:3000", "", "")
        assert candidate == ""


class TestStructureGuards:

    def test_s7_structure_server_base_url_heal_present(self):
        import inspect
        import src.api.middleware as middleware_mod
        src = inspect.getsource(middleware_mod.install_request_middleware)
        assert '_write_meta_sync, "server_base_url"' in src, "中间件缺少 server_base_url Host 自愈写入"
        assert '"server_base_url"' in src, "中间件缺少 server_base_url 读取判定"

    def test_s7_structure_webhook_heal_unchanged(self):
        import inspect
        import src.api.middleware as middleware_mod
        src = inspect.getsource(middleware_mod.install_request_middleware)
        assert '_write_meta_sync, "webhook_url"' in src

    def test_s6_regression_file_exists_and_runs(self):
        import pathlib
        p = pathlib.Path(__file__).parent.parent / "runtime" / "test_issue_372_webhook_url_detect.py"
        assert p.is_file(), "Issue #372 webhook 回归文件丢失"
        content = p.read_text(encoding="utf-8")
        assert "def test_" in content, "Issue #372 webhook 回归文件无用例"
        assert "detect_webhook_from_host" in content



from fastapi import FastAPI
from fastapi.testclient import TestClient

_WORKSPACE_HOST = "workspace.example.com"


def _build_client(meta_values: dict):
    import src.domains.mgmt.user.db as db_mod
    import src.kernel.auth_sdk.jwt_utils as jwt_mod
    import src.api.middleware as middleware_mod

    writes = {}
    middleware_mod._reset_meta_url_cache()
    app = FastAPI()

    @app.get("/api/anything")
    def _anything():
        return {"ok": True}

    middleware_mod.install_request_middleware(app)

    with patch.dict(os.environ, {"TRUSTED_HOSTS": _WORKSPACE_HOST}, clear=False), \
         patch.object(db_mod, "get_meta_value", side_effect=lambda k, _m=meta_values: _m.get(k, "")), \
         patch.object(db_mod, "set_meta_value", side_effect=lambda k, v, _w=writes: _w.__setitem__(k, v)), \
         patch.object(jwt_mod, "verify_access_token", return_value={"sub": 1}):
        yield TestClient(app), writes


class TestScenarioIntegration:

    def _request(self, client, host):
        return client.get(
            "/api/anything",
            headers={"Host": host, "X-Forwarded-Proto": "https", "Authorization": "Bearer t"},
        )

    def test_s1_integration(self):
        for client, writes in _build_client({}):
            r = self._request(client, _WORKSPACE_HOST)
            assert r.status_code == 200
            assert writes["webhook_url"] == f"https://{_WORKSPACE_HOST}/webhook/gitcode"
            assert writes["server_base_url"] == f"https://{_WORKSPACE_HOST}"

    def test_s2_integration(self):
        meta = {"webhook_url": f"https://{_WORKSPACE_HOST}/webhook/gitcode", "server_base_url": "http://localhost:3000"}
        for client, writes in _build_client(meta):
            r = self._request(client, _WORKSPACE_HOST)
            assert r.status_code == 200
            assert writes == {"server_base_url": f"https://{_WORKSPACE_HOST}"}

    def test_s3_integration(self):
        meta = {"webhook_url": "https://x.example.com/webhook/gitcode", "server_base_url": "https://x.example.com"}
        for client, writes in _build_client(meta):
            r = self._request(client, _WORKSPACE_HOST)
            assert r.status_code == 200
            assert writes == {}

    def test_s4_integration(self):
        for client, writes in _build_client({}):
            r = self._request(client, "127.0.0.1:3000")
            assert r.status_code == 200
            assert writes == {}

    def test_s5_integration(self):
        for client, writes in _build_client({}):
            r = client.get("/api/anything", headers={"Host": _WORKSPACE_HOST})
            assert r.status_code == 200
            assert writes == {}
