import os
import sys

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient


def test_ping_no_auth_ok():
    from src.api.main import app
    c = TestClient(app)
    r = c.get("/api/ping")
    assert r.status_code == 200
    data = r.json()
    assert data.get("ok") is True
    assert data.get("ts")


def test_ping_is_not_loopback_only():
    from src.api.main import app
    c = TestClient(app)
    health = c.get("/health")
    assert health.status_code == 403
    r = c.get("/api/ping")
    assert r.status_code == 200
