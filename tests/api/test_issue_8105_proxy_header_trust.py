import hmac

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from src.api.server_common import attach_health, is_direct_loopback, is_loopback
from src.domains.authz import routes as authz_routes
from src.domains.authz.routes import require_service, router as authz_router
from src.domains.mgmt.auth.client_ip import get_client_ip
from src.kernel.auth_sdk import service_token
from src.kernel.auth_sdk.internal_middleware import InternalAuthMiddleware


def _req(peer: str, headers: dict | None = None):
    from types import SimpleNamespace

    return SimpleNamespace(
        client=SimpleNamespace(host=peer),
        headers=Headers(headers or {}),
    )


def _internal_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(InternalAuthMiddleware)

    @app.get("/internal/ping")
    def internal_ping():
        return PlainTextResponse("ok")

    return app


class TestLoopbackTrust:
    def test_forwarded_header_disqualifies_loopback(self):
        req = _req("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"})
        assert is_loopback(req) is False
        assert is_direct_loopback(req) is False

    def test_direct_loopback_still_trusted(self):
        assert is_loopback(_req("127.0.0.1")) is True
        assert is_loopback(_req("::1")) is True
        assert is_loopback(_req("10.1.2.3")) is False

    def test_health_realtime_rejects_forged_loopback(self):
        app = FastAPI()
        attach_health(app, readiness=True)
        with TestClient(app, client=("198.51.100.7", 50000)) as client:
            resp = client.get("/health/realtime", headers={"X-Forwarded-For": "127.0.0.1"})
        assert resp.status_code == 403


class TestInternalMiddleware:
    def test_forged_loopback_with_forwarded_header_rejected(self, monkeypatch):
        monkeypatch.setattr(service_token, "SERVICE_SECRET", "")
        monkeypatch.delenv("GRAPE_MODE", raising=False)
        with TestClient(_internal_app(), client=("198.51.100.7", 50000)) as client:
            resp = client.get("/internal/ping", headers={"X-Forwarded-For": "127.0.0.1"})
        assert resp.status_code == 403

    def test_non_loopback_single_mode_rejected(self, monkeypatch):
        monkeypatch.setattr(service_token, "SERVICE_SECRET", "")
        monkeypatch.delenv("GRAPE_MODE", raising=False)
        with TestClient(_internal_app(), client=("198.51.100.7", 50000)) as client:
            assert client.get("/internal/ping").status_code == 403

    def test_direct_loopback_single_mode_without_secret_allowed(self, monkeypatch):
        monkeypatch.setattr(service_token, "SERVICE_SECRET", "")
        monkeypatch.delenv("GRAPE_MODE", raising=False)
        with TestClient(_internal_app(), client=("127.0.0.1", 50000)) as client:
            assert client.get("/internal/ping").status_code == 200

    def test_configured_secret_always_verified(self, monkeypatch):
        monkeypatch.setattr(service_token, "SERVICE_SECRET", "s3cr3t-value")
        monkeypatch.delenv("GRAPE_MODE", raising=False)
        with TestClient(_internal_app(), client=("127.0.0.1", 50000)) as client:
            assert client.get("/internal/ping").status_code == 401
            token = service_token.generate_service_token("mgmt")
            resp = client.get("/internal/ping", headers={"X-Service-Token": token})
        assert resp.status_code == 200


class TestClientIpResolution:
    def test_trusted_proxy_takes_rightmost_untrusted_hop(self, monkeypatch):
        monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1")
        req = _req("127.0.0.1", {"X-Forwarded-For": "1.1.1.1, 2.2.2.2"})
        assert get_client_ip(req) == "2.2.2.2"

    def test_untrusted_peer_ignores_forwarded_header(self, monkeypatch):
        monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1")
        req = _req("9.9.9.9", {"X-Forwarded-For": "1.1.1.1"})
        assert get_client_ip(req) == "9.9.9.9"


class TestAuthzFailClosed:
    def _clear_env(self, monkeypatch):
        for name in (
            "GRAPE_AUTHZ_TOKEN",
            "GRAPE_AUTHZ_STRICT",
            "GRAPE_AUTHZ_ALLOW_LOOPBACK",
        ):
            monkeypatch.delenv(name, raising=False)

    def test_v1_endpoints_fail_closed_without_token(self, monkeypatch):
        self._clear_env(monkeypatch)
        app = FastAPI()
        app.include_router(authz_router)
        with TestClient(app, client=("198.51.100.7", 50000)) as client:
            for path in ("/v1/roles", "/v1/bindings"):
                assert client.get(path).status_code in (401, 503)

    def test_missing_token_denied_even_on_loopback(self, monkeypatch):
        self._clear_env(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            require_service(_req("127.0.0.1"))
        assert exc.value.status_code in (401, 503)

    def test_token_compared_with_constant_time_primitive(self, monkeypatch):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("GRAPE_AUTHZ_TOKEN", "top-secret")
        seen = []
        real = hmac.compare_digest

        def spy(left, right):
            seen.append((left, right))
            return real(left, right)

        monkeypatch.setattr(authz_routes.hmac, "compare_digest", spy)
        require_service(_req("198.51.100.7"), "top-secret")
        assert seen
        with pytest.raises(HTTPException) as exc:
            require_service(_req("198.51.100.7"), "wrong")
        assert exc.value.status_code == 401
        with pytest.raises(HTTPException) as exc:
            require_service(_req("198.51.100.7"), "töp-sëcret")
        assert exc.value.status_code == 401

    def test_dev_loopback_allow_is_explicit_and_direct_only(self, monkeypatch):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("GRAPE_AUTHZ_ALLOW_LOOPBACK", "1")
        require_service(_req("127.0.0.1"))
        with pytest.raises(HTTPException):
            require_service(_req("198.51.100.7", {"X-Forwarded-For": "127.0.0.1"}))