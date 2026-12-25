import asyncio
import time
from contextlib import contextmanager

import httpx
import pytest

from src.kernel import bulk_read, session_manager


class _ForbiddenLock:
    def __enter__(self):
        raise AssertionError("db_lock must not be acquired by readiness probe")

    def __exit__(self, *exc):
        return False


class _Cursor:
    def execute(self, *args, **kwargs):
        return self

    def fetchone(self):
        return (1,)


@pytest.fixture
def slow_probe(monkeypatch):
    delay = {"seconds": 0.2}

    @contextmanager
    def _reader(domain=""):
        time.sleep(delay["seconds"])
        yield _Cursor()

    monkeypatch.setattr(bulk_read, "reader", _reader)
    monkeypatch.setattr(session_manager, "db_lock", _ForbiddenLock())
    import src.domains.runtime.public as runtime_public
    monkeypatch.setattr(runtime_public, "health_task_rows_total", lambda: 1)
    import src.api.health_endpoints as health_endpoints
    monkeypatch.setattr(
        health_endpoints,
        "_skill_consistency_agg_cached",
        lambda days=7: {"status": "ok", "detail": ""},
    )
    return delay


def _server_common_app():
    from fastapi import FastAPI
    from src.api.server_common import attach_health

    app = FastAPI()
    attach_health(app, service_name="issue-7976", readiness=True)
    return app


def _health_endpoints_app():
    from fastapi import FastAPI
    from src.api.health_endpoints import install_health_endpoints

    app = FastAPI()
    install_health_endpoints(app, service_name="issue-7976")
    return app


async def _request_with_heartbeat(app, path):
    ticks = 0
    running = {"on": True}

    async def _beat():
        nonlocal ticks
        while running["on"]:
            ticks += 1
            await asyncio.sleep(0.01)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://issue-7976.test") as client:
        beat = asyncio.create_task(_beat())
        resp = await client.get(path, headers={"X-Forwarded-For": "127.0.0.1"})
        running["on"] = False
        await beat
    return resp, ticks


@pytest.mark.parametrize("app_factory,path", [
    (_server_common_app, "/readyz"),
    (_server_common_app, "/healthz"),
    (_health_endpoints_app, "/readyz"),
    (_health_endpoints_app, "/healthz"),
])
def test_readiness_probe_runs_off_event_loop_without_db_lock(slow_probe, app_factory, path):
    resp, ticks = asyncio.run(_request_with_heartbeat(app_factory(), path))
    assert resp.status_code == 200
    assert resp.json()["checks"]["db"] == "ok"
    assert resp.json()["checks"]["tables"] == "ok"
    assert ticks >= 5, f"event loop was blocked during slow probe (ticks={ticks})"


def test_readiness_probe_failure_maps_to_not_ready(slow_probe, monkeypatch):
    @contextmanager
    def _failing_reader(domain=""):
        time.sleep(0.05)
        raise RuntimeError("probe boom")
        yield

    monkeypatch.setattr(bulk_read, "reader", _failing_reader)
    resp, _ = asyncio.run(_request_with_heartbeat(_server_common_app(), "/readyz"))
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["db"].startswith("error: probe boom")
    assert body["checks"]["tables"] == "unknown"