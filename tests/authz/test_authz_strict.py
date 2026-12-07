"""生产守卫：服务身份必填、契约版本必带（strict 模式）。"""

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def make_client(tmp_path, monkeypatch):
    def _make(**env):
        for key in ("GRAPE_AUTHZ_TOKEN", "GRAPE_AUTHZ_STRICT"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        from src.api.grape_authz_server import app
        from src.domains.authz import db

        db.reset()
        return TestClient(app)

    return _make


def test_strict_without_token_config_is_503(make_client):
    with make_client(GRAPE_AUTHZ_STRICT="1") as client:
        res = client.get("/v1/subjects")
        assert res.status_code == 503
        assert res.json()["detail"]["error_code"] == "AUTHZ_TOKEN_NOT_CONFIGURED"


def test_strict_wrong_token_is_401(make_client):
    with make_client(GRAPE_AUTHZ_STRICT="1", GRAPE_AUTHZ_TOKEN="s3cret") as client:
        res = client.get("/v1/subjects", headers={"X-Authz-Token": "wrong"})
        assert res.status_code == 401
        assert res.json()["detail"]["error_code"] == "AUTHZ_TOKEN_INVALID"


def test_strict_missing_contract_version_is_503(make_client):
    with make_client(GRAPE_AUTHZ_STRICT="1", GRAPE_AUTHZ_TOKEN="s3cret") as client:
        res = client.get("/v1/subjects", headers={"X-Authz-Token": "s3cret"})
        assert res.status_code == 503
        assert res.json()["detail"]["error_code"] == "CONTRACT_VERSION_REQUIRED"


def test_strict_with_token_and_version_is_200(make_client):
    from src.api.contract_versioning import CONTRACT_VERSION

    with make_client(GRAPE_AUTHZ_STRICT="1", GRAPE_AUTHZ_TOKEN="s3cret") as client:
        res = client.get("/v1/subjects", headers={
            "X-Authz-Token": "s3cret", "X-Contract-Version": CONTRACT_VERSION,
        })
        assert res.status_code == 200
        assert "items" in res.json()