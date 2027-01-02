import pytest
from fastapi.testclient import TestClient

from src.api import deps

MEMBER = {"id": "cidval1", "username": "cidval_member", "auth_type": "jwt",
          "is_platform_admin": False}


@pytest.fixture
def client():
    from src.api.main import app
    app.dependency_overrides[deps.require_org_member] = lambda: dict(MEMBER)
    yield TestClient(app)
    app.dependency_overrides.pop(deps.require_org_member, None)


def test_non_numeric_cid_is_rejected_as_bad_request(client):
    r = client.put("/api/settings/runtime-credentials/not-a-number/repos",
                   json={"repo_keys": ["github:cidval/repo"]})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["message"] == "凭据 id 无效"
