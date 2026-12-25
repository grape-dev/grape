"""authz 内嵌 mgmt · 库结构与本地点判定冒烟。"""

import pytest

EXPECTED_TABLES = {
    "grape_t_auth_subject",
    "grape_t_auth_bundle",
    "grape_t_auth_bundle_capability",
    "grape_t_auth_capability",
    "grape_t_auth_binding",
    "grape_t_auth_meta",
    "grape_t_auth_decision_log",
    "grape_t_auth_vcs_snapshot",
}


@pytest.fixture()
def auth_db(tmp_path, monkeypatch):
    path = tmp_path / "authz.sqlite"
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(path))
    from src.domains.authz import db

    db.reset()
    db.init()
    yield path
    db.reset()


def test_schema_has_all_tables(auth_db):
    from src.domains.authz import db

    names = set(db.conn().table_names())
    missing = EXPECTED_TABLES - names
    assert not missing, f"missing tables: {sorted(missing)}"


def test_init_is_idempotent(auth_db):
    from src.domains.authz import db

    first = set(db.conn().table_names())
    db.reset()
    db.init()
    second = set(db.conn().table_names())
    assert {t for t in first if t.startswith("grape_t_auth_")} == EXPECTED_TABLES
    assert second == first


def test_subject_rejects_unknown_kind(auth_db):
    import sqlite3

    from src.domains.authz import db

    with pytest.raises(sqlite3.IntegrityError):
        db.conn().execute(
            "INSERT INTO grape_t_auth_subject(id,kind,external_ref) VALUES(?,?,?)",
            ("s1", "robot", "x:1"),
        )
        db.conn().commit()


def test_local_decision_returns_reason(auth_db):
    from src.domains.authz import service

    res = service.decide({
        "subject": "grape:nobody",
        "capability": "repo.code.read",
        "scope": "org:acme/repo:A",
        "credential": {"kind": "jwt", "tier": "write"},
    })
    assert res["allow"] is False
    assert res["reason"] == "SUBJECT_DISABLED"