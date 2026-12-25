import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest


UID = "route-user-3732"


@pytest.fixture(autouse=True)
def _reset_db_registry_state():
    from src.kernel import db_registry
    db_registry._retry_after.clear()
    db_registry._forbidden.clear()
    yield
    db_registry._retry_after.clear()
    db_registry._forbidden.clear()


@pytest.fixture()
def mgmt_engine(monkeypatch, tmp_path):
    from src.kernel.persistence import engine as engine_mod
    mgmt_db = tmp_path / "mgmt.db"
    monkeypatch.setenv("GRAPE_DSN_MGMT", f"sqlite:///{mgmt_db}")
    eng = engine_mod.get_domain_engine("mgmt")
    yield eng
    eng.dispose()


def _seed_mgmt_identity(eng, user_id=UID, provider="gitcode", status=1,
                        access_token=""):
    from sqlalchemy.orm import sessionmaker
    from src.kernel.persistence.models import Base, ExternalIdentityModel
    Base.metadata.create_all(eng, tables=[ExternalIdentityModel.__table__])
    s = sessionmaker(bind=eng)()
    s.add(ExternalIdentityModel(id=f"id-{provider}", grape_user_id=user_id,
                                provider=provider, external_id="ext-1",
                                external_login=f"login-{provider}",
                                external_name="", external_avatar="",
                                access_token=access_token, refresh_token="",
                                token_expires_at="", metadata_json="{}",
                                status=status, created_at="2026-11-22"))
    s.commit()
    s.close()



def test_domain_engine_falls_back_without_dsn(monkeypatch):
    monkeypatch.delenv("GRAPE_DSN_MGMT", raising=False)
    monkeypatch.delenv("GRAPE_DSN_RUNTIME", raising=False)
    monkeypatch.delenv("GRAPE_DSN_INSIGHT", raising=False)
    monkeypatch.delenv("GRAPE_DOMAIN_LIB", raising=False)
    from src.kernel.persistence.engine import get_domain_engine, get_engine
    assert get_domain_engine("mgmt") is get_engine()


def test_uow_noarg_unchanged():
    from src.kernel.persistence.engine import get_engine
    from src.kernel.persistence.uow import uow
    with uow() as session:
        assert session.bind is get_engine()



def test_domain_engine_routes_to_dsn_db(monkeypatch):
    from urllib.parse import quote_plus
    from src.kernel.persistence import engine as engine_mod

    password = "pa@ss:w/rd#1"
    dsn = (f"mysql://u:{quote_plus(password)}"
           "@db-host:3307/grape_test_mgmt?charset=utf8mb4")
    monkeypatch.setenv("GRAPE_DSN_MGMT", dsn)

    from src.kernel import db_registry
    assert db_registry.parse_dsn(dsn)["password"] == password

    eng = engine_mod.get_domain_engine("mgmt")
    try:
        assert eng.url.drivername == "mysql+pymysql"
        assert eng.url.database == "grape_test_mgmt"
        assert eng.url.host == "db-host"
        assert eng.url.port == 3307
        assert eng.url.password == password
        assert engine_mod.get_domain_engine("mgmt") is eng
    finally:
        eng.dispose()
        engine_mod.cache_clear()



def test_identity_reads_hit_mgmt_db_not_process_db(mgmt_engine):
    from src.domains.mgmt.auth.grape_account_db import (
        get_user_identities,
        get_user_identities_with_tokens,
        list_platform_links,
    )
    from src.kernel.session_manager import db, db_lock
    _seed_mgmt_identity(mgmt_engine)

    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM external_identities WHERE grape_user_id=?",
                  (UID,))
        assert c.fetchone()[0] == 0

    idents = get_user_identities_with_tokens(UID)
    assert [i["provider"] for i in idents] == ["gitcode"], \
        "ORM 读未路由到 mgmt 域库（仍打进程主库，1146 会被吞成空列表）"
    assert idents[0]["external_login"] == "login-gitcode"

    idents2 = get_user_identities(UID)
    assert [i["provider"] for i in idents2] == ["gitcode"]

    links = list_platform_links(UID)
    routed = [l for l in links if l.get("provider") == "gitcode"]
    assert routed and routed[0]["source"] == "identity"



def test_with_tokens_lenient_vs_strict(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPE_DSN_MGMT",
                       f"sqlite:///{tmp_path / 'mgmt_empty.db'}")
    from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
    assert get_user_identities_with_tokens(UID) == []
    with pytest.raises(Exception):
        get_user_identities_with_tokens(UID, strict=True)


def test_platform_links_strict_reports_token_scan_degraded(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPE_DSN_MGMT",
                       f"sqlite:///{tmp_path / 'mgmt_empty_links.db'}")
    from src.domains.mgmt.auth.grape_account_db import list_platform_links
    assert list_platform_links(UID) == []
    with pytest.raises(RuntimeError) as ei:
        list_platform_links(UID, strict=True)
    assert "token_scan" in str(ei.value)


def test_caller_degrade_reason_visible(monkeypatch, tmp_path, caplog):
    import logging
    monkeypatch.setenv("GRAPE_DSN_MGMT",
                       f"sqlite:///{tmp_path / 'mgmt_empty.db'}")
    from src.domains.mgmt.auth.repo_roles import _get_platform_login
    with caplog.at_level(logging.WARNING):
        assert _get_platform_login({"id": UID}, "gitcode") == ""
    assert any("mgmt_read_failed" in r.getMessage() for r in caplog.records)



def _fake_conn_factory(has_table=True):
    class _FakeCursor:
        def __init__(self):
            self.queries = []
        def execute(self, sql, params=None):
            self.queries.append((sql, params))
            return self
        def fetchone(self):
            return ("yes",) if has_table else None
        def close(self):
            pass
    class _FakeConn:
        def __init__(self):
            self.cur = _FakeCursor()
        def cursor(self):
            return self.cur
        def close(self):
            pass
    return _FakeConn()


def test_startup_check_flags_table_residency_mismatch(monkeypatch):
    from src.kernel import db_registry
    monkeypatch.setenv("GRAPE_DSN_MGMT",
                       "mysql://u:p@db-host:3307/grape_test_mgmt")
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn_factory(False))
    problems = db_registry.warn_domain_table_residency("mgmt")
    assert any("external_identities" in p for p in problems)


def test_startup_check_flags_worker_missing_mgmt_dsn(monkeypatch):
    from src.kernel import db_registry
    monkeypatch.setenv("GRAPE_DSN_RUNTIME",
                       "mysql://u:p@db-host:3307/grape_test_runtime")
    monkeypatch.delenv("GRAPE_DSN_MGMT", raising=False)
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn_factory(True))
    problems = db_registry.warn_domain_table_residency("worker")
    assert any("GRAPE_DSN_MGMT" in p for p in problems)


def test_startup_check_silent_in_single_db(monkeypatch):
    from src.kernel import db_registry
    for k in ("GRAPE_DSN_MGMT", "GRAPE_DSN_RUNTIME", "GRAPE_DSN_INSIGHT"):
        monkeypatch.delenv(k, raising=False)
    assert db_registry.warn_domain_table_residency("worker") == []
