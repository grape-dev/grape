import os
from unittest.mock import patch

import pytest

os.environ.setdefault("GRAPE_DB_PATH", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".tmp_issue1104.db"))

from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key, require_no_session_token
from src.api.main import app
from src.kernel.session_manager import db, db_lock

_MOCK_USER = {"id": 1, "username": "issue1104", "auth_type": "api_key"}


@pytest.fixture()
def client():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: dict(_MOCK_USER)
    app.dependency_overrides[require_no_session_token] = lambda: dict(_MOCK_USER)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'issue1104-rt-%'")
        c.execute("INSERT INTO agent_runtimes (name, credential_id, status) "
                  "VALUES ('issue1104-rt-exists', 0, 'online')")
        db.commit()
    yield TestClient(app)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'issue1104-rt-%'")
        db.commit()
    app.dependency_overrides.clear()


def _existing_runtime_id() -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM agent_runtimes WHERE name='issue1104-rt-exists'")
        return c.fetchone()[0]


class TestMachineHealthUnknownRuntime404:

    def test_unknown_runtime_404(self, client):
        with patch("src.domains.runtime.engine.health_scorer.get_health_score") as m:
            r = client.get("/api/runtime/admin/machine-health/999999")
        assert r.status_code == 404, r.text
        assert m.await_count if hasattr(m, "await_count") else m.called is False
        body = r.json()
        assert body.get("detail", {}).get("code") == 404, body
        assert body.get("detail", {}).get("message") == "runtime not found", body

    def test_existing_runtime_detail_ok(self, client):
        rid = _existing_runtime_id()
        r = client.get(f"/api/runtime/admin/machine-health/{rid}")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data.get("runtime_id") == rid, data
        assert data.get("engine_name"), data

    def test_zero_runtime_id_404(self, client):
        r = client.get("/api/runtime/admin/machine-health/0")
        assert r.status_code == 404, r.text
