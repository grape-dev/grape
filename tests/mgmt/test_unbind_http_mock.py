import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mock_db import MockDB, install_mock_db


@pytest.fixture()
def app_and_client(monkeypatch):
    from src.domains.mgmt.routes.grape_auth import router, unbind_provider
    from src.api.deps import require_jwt_only

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_jwt_only] = lambda: {"id": 33, "username": "mock_user"}
    return app, TestClient(app)


def _mock_unbind_db(monkeypatch, *, path_a_rows=(), path_b_rows=(), count_rows=((0,),),
                    ident_deleted=True, has_pwd=True, ident_count=2):
    db = MockDB()
    db.register("SELECT COUNT(*) FROM managed_repos", lambda sql, p: [tuple(r) for r in count_rows])
    db.register("INNER JOIN user_repos", lambda sql, p: [tuple(r) for r in path_a_rows])
    db.register("WHERE host_user_id=?", lambda sql, p: [tuple(r) for r in path_b_rows])
    db.register("DELETE FROM user_repos", [])
    db.register("UPDATE unified_user_mapping", [])
    install_mock_db(monkeypatch, db)

    calls = {}
    import src.domains.mgmt.auth.grape_account_db as gad
    monkeypatch.setattr(gad, "delete_external_identity",
                        lambda uid, p, **kw: calls.setdefault("deleted", []).append((uid, p)) or ident_deleted)
    monkeypatch.setattr(gad, "count_user_identities", lambda uid: ident_count)
    monkeypatch.setattr(gad, "has_password", lambda uid: has_pwd)
    monkeypatch.setattr(gad, "get_user_identities", lambda uid: [])
    monkeypatch.setattr(gad, "clear_placeholder_email", lambda uid, p: True)
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "delete_credential", lambda uid, key: None)
    import src.domains.mgmt.routes.grape_auth as ga
    monkeypatch.setattr(ga, "delete_external_identity", gad.delete_external_identity)
    monkeypatch.setattr(ga, "count_user_identities", gad.count_user_identities)
    monkeypatch.setattr(ga, "has_password", gad.has_password)
    monkeypatch.setattr(ga, "get_user_identities", gad.get_user_identities)
    import src.domains.mgmt.auth.audit as audit
    monkeypatch.setattr(audit, "log_audit", lambda *a, **kw: calls.setdefault("audit", []).append((a, kw)))
    return db, calls



def test_s1_u1_unbind_confirm_false_returns_409_with_warehouses(app_and_client, monkeypatch):
    app, client = app_and_client
    _mock_unbind_db(monkeypatch,
                    path_a_rows=[("gitcode:mock-user/repo-a",)],
                    path_b_rows=[("gitcode:mock-user/repo-b",)])
    r = client.delete("/api/auth/bind/gitcode?confirm=false")
    assert r.status_code == 409
    body = r.json()["detail"]
    assert set(body["warehouses"]) == {"gitcode:mock-user/repo-a", "gitcode:mock-user/repo-b"}
    assert body["need_confirm"] is True


def test_s1_u1_sql_is_standard_parameterized_like(app_and_client, monkeypatch):
    app, client = app_and_client
    db, _ = _mock_unbind_db(monkeypatch, path_a_rows=[("gitcode:x/y",)])
    client.delete("/api/auth/bind/gitcode?confirm=false")
    joins = [sql for sql, _ in db.cursor().queries if "INNER JOIN user_repos" in sql]
    assert joins, db.cursor().queries
    for sql in joins:
        assert "ESCAPE" not in sql and "\\" not in sql, sql
        assert "LIKE ?" not in sql, f"前缀过滤又回到 LIKE（通配符风险）: {sql}"
        assert "substr(m.repo_key, 1, ?) = ?" in sql, sql
    prefix_params = [p for sql, p in db.cursor().queries if "substr(m.repo_key" in sql]
    assert prefix_params, "未记录前缀过滤的参数"
    assert any(isinstance(p, tuple) and p[-1] == "gitcode:" for p in prefix_params), prefix_params



def test_s1_u2_unbind_confirm_true_full_flow(app_and_client, monkeypatch):
    app, client = app_and_client
    db, calls = _mock_unbind_db(monkeypatch, count_rows=((2,),))
    r = client.delete("/api/auth/bind/gitcode?confirm=true")
    assert r.status_code == 200
    body = r.json()
    assert body["message"] == "解绑成功"
    assert body["affected_repos"] == 2
    assert body["partial"] is False
    assert calls.get("deleted") == [(33, "gitcode")]
    assert calls.get("audit"), "审计缺失"
    dels = [sql for sql, _ in db.cursor().queries if sql.startswith("DELETE FROM user_repos")]
    assert dels and "ESCAPE" not in dels[0] and "substr(repo_key, 1, ?) = ?" in dels[0], dels
    assert any("UPDATE unified_user_mapping" in sql for sql, _ in db.cursor().queries)


def test_s1_u2_user_repos_failure_partial_visible(app_and_client, monkeypatch):
    app, client = app_and_client
    db, calls = _mock_unbind_db(monkeypatch)

    class FailingCursor(db.cursor().__class__):
        def execute(self, sql, params=()):
            if sql.startswith("DELETE FROM user_repos"):
                raise RuntimeError("mock db failure")
            return super().execute(sql, params)

    monkeypatch.setattr(db, "cursor", lambda: FailingCursor(db), raising=False)
    r = client.delete("/api/auth/bind/gitcode?confirm=true")
    assert r.status_code == 200
    assert r.json()["partial"] is True



def test_s1_u3_affected_count_failure_returns_unknown(app_and_client, monkeypatch):
    app, client = app_and_client
    db, _ = _mock_unbind_db(monkeypatch)

    class FailingCursor(db.cursor().__class__):
        def execute(self, sql, params=()):
            if sql.startswith("SELECT COUNT(*) FROM managed_repos"):
                raise RuntimeError("mock count failure")
            return super().execute(sql, params)

    monkeypatch.setattr(db, "cursor", lambda: FailingCursor(db), raising=False)
    r = client.delete("/api/auth/bind/gitcode?confirm=true")
    assert r.status_code == 200
    assert r.json()["affected_repos"] == -1



def test_s1_u4_last_login_method_guard(app_and_client, monkeypatch):
    app, client = app_and_client
    _mock_unbind_db(monkeypatch, has_pwd=False, ident_count=1)
    r = client.delete("/api/auth/bind/gitcode?confirm=true")
    assert r.status_code == 400
    body = r.json()["detail"]
    assert body["need_set_password"] is True



def test_s1_u5_unknown_provider_rejected(app_and_client, monkeypatch):
    app, client = app_and_client
    db, _ = _mock_unbind_db(monkeypatch)
    r = client.delete("/api/auth/bind/foo?confirm=true")
    assert r.status_code == 400
    assert db.cursor().queries == []
