from contextlib import nullcontext

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.domains.mgmt.auth import audit as audit_mod
from src.domains.mgmt.audit import admin_query
from src.domains.mgmt.routes.internal import readonly_router


def _client():
    app = FastAPI()
    app.include_router(readonly_router)
    return TestClient(app)


def test_admin_audit_routes_bind_params_and_errors(monkeypatch):
    captured = {}

    def fake_query(db, **kwargs):
        captured["db"] = db
        captured["kwargs"] = kwargs
        return {"items": [], "total": 0}

    monkeypatch.setattr(audit_mod, "db_lock", nullcontext())
    monkeypatch.setattr(audit_mod, "db", object())
    monkeypatch.setattr(admin_query, "query", fake_query)
    monkeypatch.setattr(admin_query, "get", lambda db, log_id: None)
    client = _client()

    resp = client.get("/internal/admin/audit-logs/platform",
                      params={"size": 10, "actorScope": "user", "actor": "alice"})
    assert resp.status_code == 200
    assert captured["kwargs"]["size"] == 10
    assert captured["kwargs"]["actor_scope"] == "user"
    assert captured["kwargs"]["actor"] == "alice"

    monkeypatch.setattr(admin_query, "query",
                        lambda db, **kwargs: (_ for _ in ()).throw(ValueError("bad time")))
    assert client.get("/internal/admin/audit-logs/platform?since=bad").status_code == 400
    assert client.get("/internal/admin/audit-logs/platform/99").status_code == 404
