"""A9 回归：authz 读接口在 off 档位下也必须 fail-closed（无权主体 403）。

背景：写接口一直是 fail_closed=True，读接口曾用 authorize（off/shadow 放行），
任意登录用户可跨租户读取成员 / 仓库 / 绑定 / 判定流水。
"""

from __future__ import annotations

from contextlib import nullcontext

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ORG = "org-read-guard"
OWNER_ID = 9
OUTSIDER_ID = 42


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.api import authz_config, authz_local
    from src.api.deps import get_current_user_or_api_key
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    authz_local.upsert_subject(f"grape:{OWNER_ID}")
    authz_local.grant(subject=f"grape:{OWNER_ID}", bundle="org-owner", scope=f"org:{ORG}")

    holder = {"user": {"id": OUTSIDER_ID, "auth_type": "jwt"}}
    app = FastAPI()
    app.include_router(authz_config.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: holder["user"]
    yield {"service": service, "db": db, "holder": holder, "client": TestClient(app)}
    db.reset()


READ_CALLS = [
    ("GET", f"/api/authz/repos?org_id={ORG}", None),
    ("GET", f"/api/authz/members?org_id={ORG}", None),
    ("GET", f"/api/authz/bindings?scope_prefix=org:{ORG}", None),
    ("GET", f"/api/authz/decisions?scope=org:{ORG}", None),
]


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_read_endpoints_fail_closed_for_outsider(env, monkeypatch, mode):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", mode)
    client = env["client"]
    for method, url, body in READ_CALLS:
        res = client.request(method, url, json=body)
        assert res.status_code == 403, f"{mode} {url} -> {res.status_code}"
        assert res.json()["detail"]["error_code"] == "PERMISSION_DENIED"


def test_read_endpoints_allow_org_owner_under_off(env, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")
    env["holder"]["user"] = {"id": OWNER_ID, "auth_type": "jwt"}
    client = env["client"]
    assert client.get(f"/api/authz/roles?org_id={ORG}").status_code == 200
    assert client.get(f"/api/authz/bindings?scope_prefix=org:{ORG}").status_code == 200
    assert client.get(f"/api/authz/decisions?scope=org:{ORG}").status_code == 200
    assert client.get(f"/api/authz/org-default?org_id={ORG}").status_code == 200


def test_unscoped_bindings_only_for_self(env):
    client = env["client"]
    # 本人主体可无作用域读
    res = client.get("/api/authz/bindings", params={"subject_ref": f"grape:{OUTSIDER_ID}"})
    assert res.status_code == 200
    # 读别人 / 不带 subject / 无作用域 -> 403
    assert client.get("/api/authz/bindings",
                      params={"subject_ref": "grape:999"}).status_code == 403
    assert client.get("/api/authz/bindings").status_code == 403


def test_effective_self_query_allowed_without_org_read(env, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")
    client = env["client"]
    res = client.get("/api/authz/effective", params={
        "subject": f"grape:{OUTSIDER_ID}", "capability": "org.member.read",
        "scope": f"org:{ORG}"})
    assert res.status_code == 200
    other = client.get("/api/authz/effective", params={
        "subject": f"grape:{OWNER_ID}", "capability": "org.member.read",
        "scope": f"org:{ORG}"})
    assert other.status_code == 403


def test_effective_self_query_rejects_foreign_actor_without_org_read(env, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")
    client = env["client"]
    res = client.get("/api/authz/effective", params={
        "subject": f"grape:{OUTSIDER_ID}", "capability": "org.member.read",
        "scope": f"org:{ORG}", "actor": f"grape:{OWNER_ID}"})
    assert res.status_code == 403
    assert "grants" not in res.json() and "grants" not in (res.json().get("detail") or {})


def test_unscoped_bindings_api_key_owner_only(env, monkeypatch):
    from src.api import authz_config

    class _Cur:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class _Db:
        def __init__(self, row):
            self.row = row

        def execute(self, *args, **kwargs):
            return _Cur(self.row)

    me = {"id": OUTSIDER_ID, "auth_type": "jwt"}
    monkeypatch.setattr("src.api.db_setup.db_lock", nullcontext())
    monkeypatch.setattr("src.api.db_setup.db", _Db((str(OUTSIDER_ID),)))
    assert authz_config._self_subject_read(me, "key:77") is True
    monkeypatch.setattr("src.api.db_setup.db", _Db((str(OWNER_ID),)))
    assert authz_config._self_subject_read(me, "key:77") is False
    assert authz_config._self_subject_read({"id": OUTSIDER_ID, "auth_type": "api_key"},
                                           "key:77") is False


def test_decision_retention_unset_disables_and_env_override(env, monkeypatch):
    service = env["service"]
    monkeypatch.delenv("GRAPE_AUTHZ_DECISION_RETENTION_DAYS", raising=False)
    assert service.decision_retention_days() is None
    assert service.prune_decisions() == 0
    monkeypatch.setenv("GRAPE_AUTHZ_DECISION_RETENTION_DAYS", "7")
    assert service.decision_retention_days() == 7
