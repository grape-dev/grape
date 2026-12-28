import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.domains.insight.track import routes, store

KEY = "unit-test-voice-key-0123456789"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GRAPE_TRACK_DEVICE_KEY", KEY)
    routes._buckets.clear()
    routes._devices_daily.clear()
    routes._sweep_at["ts"] = 0.0


def _app(user=None):
    app = FastAPI()
    app.include_router(routes.router)
    if user is not None:
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    return app


def _client(user=None):
    return TestClient(_app(user))


def _body(**overrides):
    body = {"app_id": "grape-kit", "kind": "complaint", "text": "hello voice"}
    body.update(overrides)
    return body


USER = {"id": "u-voice", "org_id": "o-voice", "token": "grape_voice"}


def test_voice_requires_auth():
    resp = _client().post("/api/track/voice", json=_body())
    assert resp.status_code == 401


def test_voice_rejects_session_token():
    resp = _client({"id": "u-tk", "token": "tk_0123456789abcdef"}).post(
        "/api/track/voice", json=_body())
    assert resp.status_code == 403
    assert resp.json()["code"] == "TOKEN_TYPE_NOT_ALLOWED"


def test_voice_endpoint_is_retired_without_writing():
    resp = _client(USER).post("/api/track/voice", json=_body())
    assert resp.status_code == 410
    data = resp.json()
    assert data["code"] == "VOICE_INGEST_RETIRED"
    assert data["replacement"] == "/api/feedback"


def test_health_exposes_only_active_track_writer_stats():
    resp = _client(USER).get("/api/track/health")
    assert resp.status_code == 200
    data = resp.json()
    assert "voice_queue_pressure" not in data
    assert "voice" not in data


def test_existing_track_endpoints_unaffected(monkeypatch):
    client = _client(USER)
    resp = client.get("/api/track/health")
    assert resp.status_code == 200 and resp.json()["ok"] is True

    monkeypatch.setattr(store.writer, "enqueue", lambda row: True)
    batch = [{"event_id": "e-reg-1", "name": "grape.panel.live", "type": "pageview",
              "ts": int(time.time() * 1000), "page": {"id": "panel"}}]
    resp = client.post("/api/track/collect",
                       json={"app": {"id": "grape-kit", "version": "0.0.0"}, "batch": batch})
    assert resp.status_code == 202, resp.text
    assert resp.json()["accepted"] == 1