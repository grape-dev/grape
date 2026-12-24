from fastapi import FastAPI
from starlette.testclient import TestClient

import src.domains.mgmt.user.db as user_db
from src.api.deps import get_current_user_or_api_key
from src.domains.mgmt.routes import version_gate


def _app(with_auth: bool = True) -> FastAPI:
    app = FastAPI()
    if with_auth:
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {
            "id": 1, "username": "t", "token": "grape_test",
        }
    app.include_router(version_gate.router)
    return app


def test_requires_token():
    resp = TestClient(_app(with_auth=False)).get("/api/version-gate")
    assert resp.status_code == 401


def test_all_empty_when_no_meta_keys(monkeypatch):
    monkeypatch.setattr(user_db, "get_meta_value", lambda key: "")

    resp = TestClient(_app()).get("/api/version-gate")

    assert resp.status_code == 200
    assert resp.json() == {"services": {
        "grape-dsh": {"recommend_min_version": "", "required_min_version": ""},
        "grape-kit": {"recommend_min_version": "", "required_min_version": ""},
    }}


def test_partial_values_pass_through(monkeypatch):
    meta = {
        "version_gate:grape-dsh:recommend_min_version": "1.1.9",
        "version_gate:grape-kit:required_min_version": "2.0.1",
    }
    monkeypatch.setattr(user_db, "get_meta_value", lambda key: meta.get(key, ""))

    body = TestClient(_app()).get("/api/version-gate").json()

    assert body["services"]["grape-dsh"] == {
        "recommend_min_version": "1.1.9", "required_min_version": "",
    }
    assert body["services"]["grape-kit"] == {
        "recommend_min_version": "", "required_min_version": "2.0.1",
    }


def test_malformed_value_falls_back_to_empty(monkeypatch):
    monkeypatch.setattr(
        user_db, "get_meta_value",
        lambda key: "abc" if key.endswith("grape-dsh:recommend_min_version") else "",
    )
    warnings = []
    monkeypatch.setattr(version_gate.log, "warning", lambda msg: warnings.append(msg))

    body = TestClient(_app()).get("/api/version-gate").json()

    assert body["services"]["grape-dsh"]["recommend_min_version"] == ""
    assert any("version_gate:grape-dsh:recommend_min_version" in w and "不是合法版本串" in w
               for w in warnings), warnings


def test_meta_read_error_is_fail_open(monkeypatch):
    def boom(key):
        raise RuntimeError("db down")

    monkeypatch.setattr(user_db, "get_meta_value", boom)
    warnings = []
    monkeypatch.setattr(version_gate.log, "warning", lambda msg: warnings.append(msg))

    resp = TestClient(_app()).get("/api/version-gate")

    assert resp.status_code == 200
    assert resp.json()["services"]["grape-dsh"] == {
        "recommend_min_version": "", "required_min_version": "",
    }
    assert len(warnings) == 4, warnings
