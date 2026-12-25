import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.agent_roles import reset_alias_hits_for_tests, to_role


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _isolate_alias_hits():
    reset_alias_hits_for_tests()
    yield
    reset_alias_hits_for_tests()


def test_health_exposes_agent_role_alias_hits(client):
    to_role("vod")
    to_role("vod")
    to_role("sre")
    resp = client.get("/api/health")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["agent_roles_alias_hits"] == {"vod": 2, "sre": 1}
    assert payload["agent_roles_alias_total"] == 3


def test_health_reports_empty_agent_role_alias_hits(client):
    payload = client.get("/api/health").json()
    assert payload["agent_roles_alias_hits"] == {}
    assert payload["agent_roles_alias_total"] == 0


def test_metrics_exposes_agent_role_alias_hits(client):
    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs

    to_role("sre")
    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert 'grape_agent_roles_alias_hits_total{alias="sre",role="releaser"}' in body