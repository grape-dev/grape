"""`GET /api/version-gate` 契约测试。

覆盖五态：无 token / 无门限 / 部分门限 / 非法值兜底 / meta 读异常（fail-open）。

不测"该不该升级"——服务端只下发门限，不做任何比较或判定，那是客户端行为。
"""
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
    """无 token → 401（不对匿名开放）。"""
    resp = TestClient(_app(with_auth=False)).get("/api/version-gate")
    assert resp.status_code == 401


def test_all_empty_when_no_meta_keys(monkeypatch):
    """4 个键都不存在 → 200，两服务两字段全空串（客户端不必判键是否存在）。"""
    monkeypatch.setattr(user_db, "get_meta_value", lambda key: "")

    resp = TestClient(_app()).get("/api/version-gate")

    assert resp.status_code == 200
    assert resp.json() == {"services": {
        "grape-dsh": {"recommend_min_version": "", "required_min_version": ""},
        "grape-kit": {"recommend_min_version": "", "required_min_version": ""},
    }}


def test_partial_values_pass_through(monkeypatch):
    """只配了部分键 → 有值的原样下发，没配的为空串。"""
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
    """非法版本串 → 该字段空串 + WARNING（不让客户端拿到解析不了的值）。"""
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
    """meta 读失败 → 200 + 全空串 + WARNING，不返 5xx（运营开关不是安全边界）。"""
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
    assert len(warnings) == 4, warnings  # 4 个键各告警一次