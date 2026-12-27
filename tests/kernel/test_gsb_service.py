from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.kernel import session_manager
from src.kernel.gsb import registry
from src.kernel.gsb.client import GsbClient
from src.kernel.gsb.router import (
    GsbService,
    init_gsb,
    resolve_base_url,
    resolve_port,
    service_name_for_role,
)


def _reset_registry() -> None:
    registry._ensure_table()
    with session_manager.db_lock:
        c = session_manager.db.cursor()
        c.execute("DELETE FROM gsb_service_registry")
        session_manager.db.commit()


@pytest.fixture(autouse=True)
def clean_registry(monkeypatch):
    for _k in (
        "GRAPE_MODE",
        "GRAPE_GSB_BASE_URL",
        "GRAPE_PROVIDER_MODE",
        "GRAPE_GSB_NAMESPACE",
        "GRAPE_MGMT_URL",
        "GRAPE_RUNTIME_URL",
        "GRAPE_INSIGHT_URL",
        "GRAPE_EVENT_URL",
    ):
        monkeypatch.delenv(_k, raising=False)
    from src.kernel.gsb import client as _client_mod

    _client_mod.reset_candidate_state()
    _reset_registry()
    yield
    _client_mod.reset_candidate_state()
    _reset_registry()




def test_role_to_service_name():
    assert service_name_for_role("mgmt") == "mgmt"
    assert service_name_for_role("event") == "event"
    assert service_name_for_role("worker") == "runtime"
    assert service_name_for_role("insight") == "insight"
    assert service_name_for_role("billing") == "billing"


def test_resolve_port_priority(monkeypatch):
    monkeypatch.delenv("GRAPE_GSB_PORT", raising=False)
    assert resolve_port("mgmt") == 38081
    assert resolve_port("worker") == 38083

    monkeypatch.setenv("GRAPE_GSB_PORT", "39999")
    assert resolve_port("insight") == 39999

    assert resolve_port("insight", 12345) == 12345


def test_resolve_base_url_priority(monkeypatch):
    monkeypatch.delenv("GRAPE_MGMT_URL", raising=False)
    monkeypatch.delenv("GRAPE_GSB_BASE_URL", raising=False)

    monkeypatch.setenv("GRAPE_MGMT_URL", "http://10.0.0.5:38081/")
    assert resolve_base_url("mgmt", 38081) == "http://10.0.0.5:38081"

    monkeypatch.setenv("GRAPE_GSB_BASE_URL", "http://mgmt.internal:38081")
    assert resolve_base_url("mgmt", 38081) == "http://mgmt.internal:38081"

    assert resolve_base_url("mgmt", 38081, base_url="http://explicit:1") == "http://explicit:1"

    monkeypatch.delenv("GRAPE_GSB_BASE_URL")
    monkeypatch.delenv("GRAPE_MGMT_URL")
    assert resolve_base_url("mgmt", 38081) == "http://127.0.0.1:38081"




def test_init_gsb_mounts_routes_and_state():
    app = FastAPI()
    svc = init_gsb(app, "worker")
    assert isinstance(svc, GsbService)
    assert svc.name == "runtime"
    assert svc.port == 38083
    assert app.state.gsb is svc

    client = TestClient(app)
    resp = client.get("/internal/gsb/services")
    assert resp.status_code == 200
    assert resp.json()["count"] == 0


def test_service_register_startup_and_shutdown():
    app = FastAPI()
    svc = init_gsb(app, "insight")

    async def cycle():
        await svc.startup()
        return svc

    asyncio.run(cycle())

    row = registry.discover_service("insight")
    assert row["base_url"] == "http://127.0.0.1:38084"
    assert row["health_url"] == "/api/ping"
    assert row["status"] == "online"
    assert '"role": "insight"' in row["metadata"]

    asyncio.run(svc.shutdown())

    assert registry.discover_service("insight") == {}
    rows = registry.list_all_services()
    assert rows[0]["status"] == "offline"


def test_internal_registry_endpoints():
    app = FastAPI()
    svc = init_gsb(app, "mgmt")
    svc.register()
    client = TestClient(app)

    resp = client.get("/internal/gsb/services")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    assert body["online"] == 1
    assert body["services"][0]["service_name"] == "mgmt"
    assert body["services"][0]["alive"] is True

    one = client.get("/internal/gsb/services/mgmt")
    assert one.status_code == 200
    assert one.json()["base_url"] == "http://127.0.0.1:38081"

    missing = client.get("/internal/gsb/services/does-not-exist")
    assert missing.status_code == 404


def test_register_failure_does_not_raise(monkeypatch):
    app = FastAPI()
    svc = init_gsb(app, "event")

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr("src.kernel.gsb.router.register_service", boom)
    asyncio.run(svc.startup())
    assert svc._registered is False

    asyncio.run(svc.shutdown())




def test_client_candidate_order_env_then_registry_then_fallback(monkeypatch):
    from src.kernel.gsb import client as _client_mod

    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://static:38083")
    registry.register_service("runtime", "http://registry:38083")

    monkeypatch.setattr(_client_mod, "_probe_reachable", lambda *a, **k: False)
    assert GsbClient("runtime", caller_name="mgmt")._candidates() == [
        "http://static:38083",
        "http://registry:38083",
    ]

    _client_mod.reset_candidate_state()
    monkeypatch.setattr(_client_mod, "_probe_reachable", lambda *a, **k: True)
    assert GsbClient("runtime", caller_name="mgmt")._candidates() == [
        "http://static:38083",
        "http://registry:38083",
        "http://127.0.0.1:38083",
    ]


def test_client_failover_to_registry_on_connect_error(monkeypatch):
    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://dead-host:38083")
    registry.register_service("runtime", "http://alive-host:38083")

    calls: list[str] = []

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class FakeHTTP:
        def request(self, method, url, headers=None, **kwargs):
            calls.append(url)
            if "dead-host" in url:
                raise httpx.ConnectError("connection refused")
            return FakeResponse()

    client = GsbClient("runtime", caller_name="mgmt")
    client._http = FakeHTTP()

    assert client.get("/internal/ping") == {"ok": True}
    assert calls == [
        "http://dead-host:38083/internal/ping",
        "http://alive-host:38083/internal/ping",
    ]


def test_client_does_not_failover_on_http_status_error(monkeypatch):
    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://one-host:38083")
    registry.register_service("runtime", "http://two-host:38083")

    calls: list[str] = []

    class FakeResponse:
        status_code = 500

        def raise_for_status(self):
            raise httpx.HTTPStatusError("500", request=None, response=None)

        def json(self):
            return {}

    class FakeHTTP:
        def request(self, method, url, headers=None, **kwargs):
            calls.append(url)
            return FakeResponse()

    client = GsbClient("runtime", caller_name="mgmt")
    client._http = FakeHTTP()

    with pytest.raises(httpx.HTTPStatusError):
        client.get("/internal/ping")

    assert calls == ["http://one-host:38083/internal/ping"]

def test_client_post_does_not_failover_on_read_timeout(monkeypatch):
    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://dead-host:38083")
    registry.register_service("runtime", "http://alive-host:38083")

    calls: list[str] = []

    class FakeHTTP:
        def request(self, method, url, headers=None, **kwargs):
            calls.append(url)
            raise httpx.ReadTimeout("read timed out")

    client = GsbClient("runtime", caller_name="mgmt")
    client._http = FakeHTTP()

    with pytest.raises(httpx.ReadTimeout):
        client.post("/internal/issues/state", json_data={"state": "done"})

    assert calls == ["http://dead-host:38083/internal/issues/state"]


def test_client_post_failovers_on_connect_error(monkeypatch):
    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://dead-host:38083")
    registry.register_service("runtime", "http://alive-host:38083")

    calls: list[str] = []

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class FakeHTTP:
        def request(self, method, url, headers=None, **kwargs):
            calls.append(url)
            if "dead-host" in url:
                raise httpx.ConnectError("connection refused")
            return FakeResponse()

    client = GsbClient("runtime", caller_name="mgmt")
    client._http = FakeHTTP()

    assert client.post("/internal/issues/state", json_data={}) == {"ok": True}
    assert calls == [
        "http://dead-host:38083/internal/issues/state",
        "http://alive-host:38083/internal/issues/state",
    ]


def test_client_get_failovers_on_read_timeout(monkeypatch):
    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://dead-host:38083")
    registry.register_service("runtime", "http://alive-host:38083")

    calls: list[str] = []

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class FakeHTTP:
        def request(self, method, url, headers=None, **kwargs):
            calls.append(url)
            if "dead-host" in url:
                raise httpx.ReadTimeout("read timed out")
            return FakeResponse()

    client = GsbClient("runtime", caller_name="mgmt")
    client._http = FakeHTTP()

    assert client.get("/internal/ping") == {"ok": True}
    assert calls == [
        "http://dead-host:38083/internal/ping",
        "http://alive-host:38083/internal/ping",
    ]


def test_heartbeat_loop_runs_periodic_purge(monkeypatch):
    purged: list[int] = []
    monkeypatch.setattr(
        "src.kernel.gsb.router.purge_stale",
        lambda: purged.append(1) or 0,
        raising=True,
    )
    monkeypatch.setattr("src.kernel.gsb.router.PURGE_EVERY_N_BEATS", 1, raising=True)
    monkeypatch.setattr(
        "src.kernel.gsb.router.heartbeat_service", lambda name: None, raising=True
    )

    app = FastAPI()
    svc = init_gsb(app, "mgmt")
    svc._registered = True

    async def _stop(_delay):
        raise asyncio.CancelledError()

    monkeypatch.setattr("src.kernel.gsb.router.asyncio.sleep", _stop, raising=True)

    asyncio.run(svc._heartbeat_loop())
    assert len(purged) == 1


def test_get_service_returns_remote_when_mode_remote(monkeypatch):
    from src.kernel.gsb.provider import get_service, decide_mode

    monkeypatch.setenv("GRAPE_PROVIDER_MODE", "remote")
    monkeypatch.delenv("GRAPE_PROCESS_ROLE", raising=False)
    monkeypatch.delenv("GRAPE_SERVICE_NAME", raising=False)
    svc = get_service("mgmt")
    assert type(svc).__name__ == "MgmtServiceLocal"
    assert type(get_service("runtime")).__name__ == "_RoutedService"
    assert decide_mode("mgmt", "get_bot_config") == "lib"
    assert decide_mode("insight", "query_metrics") == "remote"
    assert decide_mode("mgmt", "verify_session_token") == "lib"


def test_get_local_service_ignores_remote_mode(monkeypatch):
    from src.kernel.gsb.provider import get_local_service, is_remote_mode

    monkeypatch.setenv("GRAPE_PROVIDER_MODE", "remote")
    assert is_remote_mode() is True
    svc = get_local_service("mgmt")
    assert type(svc).__name__ == "MgmtServiceLocal"


def test_internal_routes_use_local_provider_only():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "src" / "domains"
    for domain in ("mgmt", "runtime", "insight"):
        src = (root / domain / "routes" / "internal.py").read_text(encoding="utf-8")
        for banned in ("get_mgmt_service()", "get_runtime_service()", "get_insight_service()"):
            assert banned not in src, f"{domain} internal routes must not call {banned}"
        assert "get_local_service" in src


def test_registry_key_namespace(monkeypatch):
    from src.kernel.gsb.router import registry_key

    monkeypatch.setenv("GRAPE_GSB_NAMESPACE", "node-b")
    assert registry_key("mgmt") == "mgmt@node-b"
    assert registry_key("mgmt", "node-a") == "mgmt@node-a"
    monkeypatch.delenv("GRAPE_GSB_NAMESPACE", raising=False)
    assert registry_key("mgmt") == "mgmt"


def test_client_prefers_namespaced_registry_entry(monkeypatch):
    registry.register_service("runtime@node-b", "http://10.0.0.9:38083")
    monkeypatch.setenv("GRAPE_GSB_NAMESPACE", "node-b")
    client = GsbClient("runtime", caller_name="mgmt")
    assert client._registry_url() == "http://10.0.0.9:38083"

    monkeypatch.setenv("GRAPE_GSB_NAMESPACE", "node-a")
    client2 = GsbClient("runtime", caller_name="mgmt")
    assert client2._registry_url() == "http://10.0.0.9:38083"


def test_gsb_client_metrics_installed_and_recorded():
    from prometheus_client import CollectorRegistry, generate_latest

    from src.kernel.gsb import metrics as gsb_metrics

    reg = CollectorRegistry()
    gsb_metrics._CLIENT_REQUESTS = None
    gsb_metrics._CLIENT_DURATION = None
    gsb_metrics.install(reg)
    gsb_metrics.observe("runtime", "mgmt", "GET", "200", 0.02)

    text = generate_latest(reg).decode()
    assert 'grape_gsb_client_requests_total{caller="mgmt",instance="",method="GET",status="200",target="runtime"} 1.0' in text
    assert "grape_gsb_client_duration_seconds_bucket" in text


def test_client_records_metric_on_success(monkeypatch):
    from src.kernel.gsb import metrics as gsb_metrics

    seen: list[tuple] = []
    monkeypatch.setattr(
        gsb_metrics,
        "observe",
        lambda **kw: seen.append((kw["target"], kw["caller"], kw["method"], str(kw["status"]))),
        raising=True,
    )

    registry.register_service("runtime", "http://alive-host:38083")

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class FakeHTTP:
        def request(self, method, url, headers=None, **kwargs):
            return FakeResponse()

    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://alive-host:38083")
    client = GsbClient("runtime", caller_name="mgmt")
    client._http = FakeHTTP()

    assert client.get("/internal/runtimes") == {"ok": True}
    assert seen == [("runtime", "mgmt", "GET", "200")]


def test_selftest_runs_probes_and_reports(monkeypatch):
    from src.kernel.gsb import selftest

    calls: list[str] = []

    class _Svc:
        def __init__(self, name):
            self.name = name

        def get_runtimes(self):
            calls.append("runtime.get_runtimes")
            return []

        def aggregate_runtime_stats(self):
            calls.append("insight.aggregate_runtime_stats")
            return {}

    monkeypatch.setenv("GRAPE_PROVIDER_MODE", "remote")
    monkeypatch.delenv("GRAPE_GSB_SELFTEST", raising=False)
    monkeypatch.setattr(selftest, "get_service", lambda name: _Svc(name), raising=True)

    assert selftest.selftest_enabled() is True
    result = selftest.run_selftest_once()
    assert result == {"runtime": "ok", "insight": "ok"}
    assert calls == ["runtime.get_runtimes", "insight.aggregate_runtime_stats"]


def test_selftest_disabled_when_local_or_off(monkeypatch):
    from src.kernel.gsb import selftest

    monkeypatch.delenv("GRAPE_PROVIDER_MODE", raising=False)
    assert selftest.selftest_enabled() is False

    monkeypatch.setenv("GRAPE_PROVIDER_MODE", "remote")
    monkeypatch.setenv("GRAPE_GSB_SELFTEST", "off")
    assert selftest.selftest_enabled() is False
