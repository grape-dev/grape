"""authz 第 5 进程 · 启动与库结构冒烟。"""

import pytest
from fastapi.testclient import TestClient

EXPECTED_TABLES = {
    "grape_t_auth_subject",
    "grape_t_auth_bundle",
    "grape_t_auth_bundle_capability",
    "grape_t_auth_capability",
    "grape_t_auth_binding",
    "grape_t_auth_deny_rule",
    "grape_t_auth_org_repo",
    "grape_t_auth_meta",
    "grape_t_auth_decision_log",
    "grape_t_auth_schema_migrations",
}


@pytest.fixture()
def auth_db(tmp_path, monkeypatch):
    path = tmp_path / "authz.sqlite"
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(path))
    from src.domains.authz import db

    db.reset()
    yield path
    db.reset()


@pytest.fixture()
def client(auth_db):
    from src.api.grape_authz_server import app

    with TestClient(app) as c:
        yield c


def test_health_ok(client):
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["dialect"] == "sqlite"
    assert body["tables"] >= len(EXPECTED_TABLES)
    assert body["schema_version"]


def test_schema_has_all_tables(auth_db):
    from src.domains.authz import db

    db.init()
    names = set(db.conn().table_names())
    missing = EXPECTED_TABLES - names
    assert not missing, f"missing tables: {sorted(missing)}"


def test_migration_is_idempotent(auth_db):
    from src.domains.authz import db

    db.init()
    first = db.conn().execute(
        "SELECT COUNT(*) AS n FROM grape_t_auth_schema_migrations"
    ).fetchone()["n"]
    db.reset()
    db.init()
    second = db.conn().execute(
        "SELECT COUNT(*) AS n FROM grape_t_auth_schema_migrations"
    ).fetchone()["n"]
    assert first == 1
    assert second == 1


def test_subject_rejects_unknown_kind(auth_db):
    import sqlite3

    from src.domains.authz import db

    db.init()
    with pytest.raises(sqlite3.IntegrityError):
        db.conn().execute(
            "INSERT INTO grape_t_auth_subject(id,kind,external_ref) VALUES(?,?,?)",
            ("s1", "robot", "x:1"),
        )
        db.conn().commit()


def test_check_endpoint_returns_decision_not_503(client):
    """判定端点必须返回判定结果；库写入不能因缺省字段把 200 变成 503。"""
    res = client.post("/v1/check", json={
        "subject": "grape:nobody",
        "capability": "repo.code.read",
        "scope": "org:acme/repo:A",
        "credential": {"kind": "jwt", "tier": "write"},
    })
    assert res.status_code == 200
    body = res.json()
    assert body["allow"] is False
    assert body["reason"] == "SUBJECT_DISABLED"
    assert body["contract_version"]