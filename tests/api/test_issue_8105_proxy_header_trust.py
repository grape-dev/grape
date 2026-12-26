{"event":"session tmpdir switched","class":"tmpfs_nonpersistent","component":"worker","task_id":"t_bf9b5db9a762","task_key":"t_bf9b5db9a762","original":"/tmp/opencode/t_bf9b5db9a762","new":"/root/grape-workspaces/gitcode/grape-dev/grape/issues/8105/pr-4822/coding/.tmp/t_bf9b5db9a762","reason":"sandbox-tmpfs","scope":"workspace","fallback":"1","engine":"hermes-worker-ecs-grape-wo-0002","worker_version":"h-ca0162d1b099","issue":7320}
import hmac
import ipaddress
import os
import subprocess
from pathlib import Path

import pytest
import yaml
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

    def test_health_stays_available_without_token_while_v1_denied(self, monkeypatch):
        self._clear_env(monkeypatch)
        monkeypatch.setattr(authz_routes.db, "health", lambda: {"ok": True, "service": "authz"})
        app = FastAPI()
        app.include_router(authz_router)
        with TestClient(app, client=("198.51.100.7", 50000)) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/v1/roles").status_code == 503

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

ROOT = Path(__file__).resolve().parents[2]
APP_SERVICES = (
    "grape-server",
    "grape-event-server",
    "grape-worker-server",
    "grape-insight-server",
)


class TestComposeProxyTrustDefaults:
    def _compose(self):
        return yaml.safe_load((ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8"))

    def test_compose_fixes_subnet_and_nginx_address_outside_loopback(self):
        compose = self._compose()
        subnet = compose["networks"]["grape"]["ipam"]["config"][0]["subnet"]
        nginx_ip = compose["services"]["nginx"]["networks"]["grape"]["ipv4_address"]
        network = ipaddress.ip_network(subnet)
        assert ipaddress.ip_address(nginx_ip) in network
        assert not ipaddress.ip_address(nginx_ip).is_loopback

    def test_app_services_default_trust_only_fixed_nginx_proxy(self):
        compose = self._compose()
        nginx_ip = compose["services"]["nginx"]["networks"]["grape"]["ipv4_address"]
        for svc in APP_SERVICES:
            service = compose["services"][svc]
            assert "grape" in service["networks"]
            cmd = " ".join(service["command"])
            assert f"--forwarded-allow-ips=${{GRAPE_FORWARDED_ALLOW_IPS:-{nginx_ip}}}" in cmd
            assert "--forwarded-allow-ips=${GRAPE_FORWARDED_ALLOW_IPS:-127.0.0.1}" not in cmd


class TestSingleContainerProxyTrustDefaults:
    def _dockerfile(self):
        return (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")

    def test_dockerfile_has_no_wildcard_forwarded_allow_ips(self):
        text = self._dockerfile()
        cmd_line = next(line for line in text.splitlines() if line.startswith("CMD "))
        assert "--proxy-headers" in cmd_line
        assert "--forwarded-allow-ips" not in cmd_line
        assert "--forwarded-allow-ips=*" not in text

    def _run_entrypoint(self, tmp_path, extra_args=(), env_overrides=None):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path / "home"),
            "GRAPE_HOSTED_BOOTSTRAP": "0",
        }
        env.update({k: str(v) for k, v in (env_overrides or {}).items()})
        entrypoint = ROOT / "deploy" / "hosted" / "entrypoint.sh"
        return subprocess.run(
            [
                "bash",
                str(entrypoint),
                "bash",
                "-c",
                'printf "%s\\n" "$@"',
                "_",
                "uvicorn",
                "src.api.main:app",
                "--proxy-headers",
                *extra_args,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_entrypoint_expands_default_proxy_source(self, tmp_path):
        proc = self._run_entrypoint(tmp_path)
        assert proc.returncode == 0, proc.stderr
        args = proc.stdout.split()
        assert args[args.index("--forwarded-allow-ips") + 1] == "127.0.0.1"

    def test_entrypoint_honors_controlled_env_override(self, tmp_path):
        proc = self._run_entrypoint(tmp_path, env_overrides={"GRAPE_FORWARDED_ALLOW_IPS": "172.28.250.10"})
        assert proc.returncode == 0, proc.stderr
        args = proc.stdout.split()
        assert args[args.index("--forwarded-allow-ips") + 1] == "172.28.250.10"

    def test_entrypoint_does_not_duplicate_explicit_proxy_source(self, tmp_path):
        proc = self._run_entrypoint(
            tmp_path,
            extra_args=("--forwarded-allow-ips=198.51.100.5",),
        )
        assert proc.returncode == 0, proc.stderr
        args = proc.stdout.split()
        assert sum(a.startswith("--forwarded-allow-ips") for a in args) == 1
        assert "--forwarded-allow-ips=198.51.100.5" in args
