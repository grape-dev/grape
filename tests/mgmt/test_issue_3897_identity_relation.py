import os
import sys

import pytest
from contextlib import contextmanager
from sqlalchemy.exc import ProgrammingError

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.kernel.persistence import uow as uow_mod
from src.domains.mgmt.auth import grape_account_db as G
from src.domains.runtime import schema_probe



class _FakeSession:
    def __init__(self):
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def _patch_sessionmaker(monkeypatch, seen: dict):
    class _Factory:
        def __call__(self):
            return _FakeSession()

    def _sessionmaker(bind, **kwargs):
        seen["bind"] = bind
        return _Factory()

    monkeypatch.setattr(uow_mod, "sessionmaker", _sessionmaker, raising=True)


def test_uow_routes_identity_domain_to_domain_engine(monkeypatch):
    seen = {}
    _patch_sessionmaker(monkeypatch, seen)
    monkeypatch.setattr(uow_mod, "get_engine", lambda: "MAIN")
    monkeypatch.setattr(uow_mod, "get_domain_engine", lambda d: f"DOMAIN:{d}")

    with uow_mod.uow("mgmt") as s:
        assert isinstance(s, _FakeSession)

    assert seen["bind"] == "DOMAIN:mgmt"
    assert s.committed and s.closed


def test_uow_default_keeps_process_db(monkeypatch):
    seen = {}
    _patch_sessionmaker(monkeypatch, seen)
    monkeypatch.setattr(uow_mod, "get_engine", lambda: "MAIN")
    monkeypatch.setattr(uow_mod, "get_domain_engine", lambda d: f"DOMAIN:{d}")

    with uow_mod.uow():
        pass

    assert seen["bind"] == "MAIN"



def _missing_table_error():
    return ProgrammingError(
        "SELECT ...",
        {},
        Exception(1146, "Table 'grape_prod_runtime.external_identities' doesn't exist"))


@contextmanager
def _raising_uow(*args):
    raise _missing_table_error()
    yield


def test_missing_relation_degrades_to_empty_and_warns_once(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    G._degraded_identity_ops.clear()
    G._degraded_identity_warned.clear()
    monkeypatch.setattr(G, "_uow", _raising_uow)

    for _ in range(5):
        assert G.get_user_identities_with_tokens("u1") == []
        assert G.get_user_identities("u1") == []

    warns = [r for r in caplog.records
             if r.levelname == "WARNING" and "identity read degraded" in r.getMessage()]
    assert len(warns) == 2
    assert any("get_user_identities_with_tokens" in r.getMessage() for r in warns)
    assert all("domain_view_freshness.py" in r.getMessage() for r in warns)
    assert len([r for r in caplog.records
                if r.levelname == "DEBUG" and "identity read degraded" in r.getMessage()]) >= 3


def test_non_relation_errors_keep_existing_warning(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    G._degraded_identity_ops.clear()
    G._degraded_identity_warned.clear()

    @contextmanager
    def _boom(*args):
        raise RuntimeError("decrypt failed")
        yield

    monkeypatch.setattr(G, "_uow", _boom)
    assert G.get_user_identities_with_tokens("u1") == []
    text = caplog.text
    assert "Get user identities with tokens failed" in text
    assert "identity read degraded" not in text


def test_business_does_not_exist_text_not_treated_as_schema_drift(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    G._degraded_identity_ops.clear()
    G._degraded_identity_warned.clear()

    @contextmanager
    def _boom(*args):
        raise RuntimeError("user does not exist")
        yield

    monkeypatch.setattr(G, "_uow", _boom)
    assert G.get_user_identities("u1") == []
    assert "Get user identities failed" in caplog.text
    assert "identity read degraded" not in caplog.text



def test_relation_kind_detects_existing_and_missing_sqlite():
    from src.kernel.session_manager import db

    c = db.cursor()
    assert schema_probe.relation_kind(c, "external_identities") == "table"
    assert schema_probe.relation_kind(c, "no_such_relation_3897") is None



def test_startup_self_check_reports_missing_relation(caplog):
    from src.api import db_setup

    caplog.set_level("WARNING")
    missing = db_setup._check_identity_relations(
        relation_kind=lambda c, t: "table" if t == "grape_accounts" else None)
    assert missing == ["external_identities"]
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errs, "缺关系必须打 ERROR（启动期可见）"
    assert "external_identities" in errs[0].getMessage()
    assert "domain_view_freshness.py" in errs[0].getMessage()


def test_startup_self_check_never_raises(caplog):
    from src.api import db_setup

    def _boom(c, t):
        raise RuntimeError("probe exploded")

    assert db_setup._check_identity_relations(relation_kind=_boom) == []


def test_startup_self_check_reports_mgmt_domain_unavailable(monkeypatch, caplog):
    from src.api import db_setup
    from src.kernel import db_registry

    def _unavailable(domain):
        raise db_registry.DomainUnavailable(
            domain, "GRAPE_DSN_MGMT missing in a three-database topology")

    monkeypatch.setattr(db_registry, "route_of", _unavailable)

    caplog.set_level("WARNING")
    assert db_setup._check_identity_relations(relation_kind=lambda c, t: "table") == []
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert msgs, "mgmt 域不可用必须打 ERROR（否则 worker/event 静默降级为无身份）"
    joined = " ".join(msgs)
    assert "mgmt" in joined
    assert "GRAPE_DSN_MGMT" in joined


def test_identity_uow_sites_use_mgmt_domain():
    import inspect
    src = inspect.getsource(G)
    assert 'uow("mgmt")' in src or "_uow(_IDENTITY_DOMAIN)" in src
    assert "with _uow() as session" not in src



def test_identity_relation_migration_creates_missing_table(tmp_path):
    import sqlite3

    from src.api import db_setup
    from src.domains.mgmt.migrations import external_identities_relation as M

    assert any(m.version == "202611230013" for m in db_setup._MIGRATIONS)

    conn = sqlite3.connect(tmp_path / "id.db")
    M.ensure_identity_relation(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(external_identities)").fetchall()]
    for col in ("status", "unbound_at", "token_expires_at", "provider", "external_id"):
        assert col in cols

    M.ensure_identity_relation(conn)
    assert M.verify_identity_relation(conn) is None
    conn.close()


def test_migration_post_check_rejects_table_missing_columns(tmp_path):
    import sqlite3

    from src.domains.mgmt.migrations import external_identities_relation as M

    conn = sqlite3.connect(tmp_path / "id_cols.db")
    conn.execute(
        "CREATE TABLE external_identities "
        "(id INTEGER PRIMARY KEY, provider TEXT, external_id TEXT)")
    with pytest.raises(RuntimeError) as ei:
        M.verify_identity_relation(conn)
    for col in ("status", "unbound_at", "token_expires_at"):
        assert col in str(ei.value), f"缺列 {col} 必须点名（否则无法定位补列失败）"
    conn.close()


def test_migration_column_ensure_is_strict(monkeypatch, tmp_path):
    import sqlite3

    from src.api import db_setup
    from src.domains.mgmt.migrations import external_identities_relation as M

    conn = sqlite3.connect(tmp_path / "id_strict.db")
    conn.execute("CREATE TABLE external_identities (id INTEGER PRIMARY KEY)")

    seen = {}

    def _fail(c, tbl, col, ddl, **kwargs):
        seen["strict"] = kwargs.get("strict")
        raise RuntimeError("simulated: INSTANT 与 INPLACE,LOCK=NONE 均失败")

    monkeypatch.setattr(db_setup, "_ensure_column", _fail)
    with pytest.raises(RuntimeError):
        M.ensure_identity_relation(conn)
    assert seen.get("strict") is True, "_ensure_column 必须传 strict=True"
    conn.close()


def test_migration_post_check_accepts_view_without_columns(tmp_path):
    import sqlite3

    from src.domains.mgmt.migrations import external_identities_relation as M

    conn = sqlite3.connect(tmp_path / "id_view.db")
    conn.execute("CREATE TABLE _src_3897 (x INTEGER)")
    conn.execute("CREATE VIEW external_identities AS SELECT x, x AS provider FROM _src_3897")
    assert M.verify_identity_relation(conn) is None
    conn.close()
