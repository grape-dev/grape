import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest

from src.domains.mgmt.routes import settings as settings_routes


@pytest.mark.atomic
async def test_backend_agents_refresh_should_not_500(monkeypatch):
    sentinel = {"runtimes": [{"name": "t511-engine", "installed": True}]}
    monkeypatch.setattr(settings_routes, "refresh_agent_runtimes", lambda user: sentinel)
    resp = await settings_routes.refresh_backend_agents(user={"id": 1, "username": "t511"})
    assert resp == sentinel
