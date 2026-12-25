import os, sys, sqlite3, uuid as _uuid

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _REPO_ROOT)

import importlib
import pytest


@pytest.fixture(autouse=True)
def _restore_global_db_state():
    saved = {k: os.environ.get(k) for k in ("DEVOPS_DB_PATH",)}
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    for mod_name in ("src.domains.mgmt.user.db", "src.domains.mgmt.auth.grape_account_db", "src.domains.mgmt.admin.db",
                     "src.domains.mgmt.user.org_db", "src.kernel.persistence.repositories",
                     "src.kernel.persistence.credential_usage_log", "src.api.deps"):
        try:
            importlib.reload(importlib.import_module(mod_name))
        except Exception:
            pass


def _fresh_db(tmp_path):
    dbp = str(tmp_path / "t.db")
    os.environ["DEVOPS_DB_PATH"] = dbp
    import importlib
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    return dbp


def test_d105_new_install_ddl_is_text_pk(tmp_path):
    dbp = _fresh_db(tmp_path)
    sql = sqlite3.connect(dbp).execute(
        "SELECT sql FROM sqlite_master WHERE name='external_identities'").fetchone()[0]
    assert "id" in sql and "TEXT PRIMARY KEY" in sql.upper().replace("  ", " ")
    assert "AUTOINCREMENT" not in sql


def test_d105_migration_stringifies_legacy_ids(tmp_path):
    dbp = str(tmp_path / "legacy.db")
    con = sqlite3.connect(dbp)
    con.execute("""
        CREATE TABLE external_identities (
            id INTEGER PRIMARY KEY AUTOINCREMENT, grape_user_id INTEGER NOT NULL,
            provider VARCHAR(32) NOT NULL, external_id VARCHAR(128) NOT NULL,
            external_login VARCHAR(128) DEFAULT '', external_name VARCHAR(128) DEFAULT '',
            external_avatar VARCHAR(512) DEFAULT '', access_token TEXT DEFAULT '',
            refresh_token TEXT DEFAULT '', token_expires_at TEXT DEFAULT '',
            metadata TEXT DEFAULT '{}', status INTEGER DEFAULT 1,
            unbound_at TEXT DEFAULT NULL, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
            UNIQUE (provider, external_id), UNIQUE (grape_user_id, provider))""")
    con.execute("INSERT INTO external_identities(id,grape_user_id,provider,external_id,status) "
                "VALUES (4,24,'gitee','u1',1), (7,25,'huawei','u2',1)")
    con.commit(); con.close()
    os.environ["DEVOPS_DB_PATH"] = dbp
    import importlib
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    con = sqlite3.connect(dbp)
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name='external_identities'").fetchone()[0]
    assert "AUTOINCREMENT" not in sql
    rows = con.execute("SELECT id, provider, grape_user_id, status FROM external_identities ORDER BY id").fetchall()
    assert rows == [("4", "gitee", "24", 1), ("7", "huawei", "25", 1)], "老值字符串化保留、行数据零丢失"


def test_d105_migration_idempotent(tmp_path):
    dbp = _fresh_db(tmp_path)
    from src.api import db_setup
    db_setup.init_database()
    con = sqlite3.connect(dbp)
    n = con.execute("SELECT COUNT(*) FROM grape_t_schema_migrations "
                    "WHERE version='202611090001'").fetchone()[0]
    assert n >= 1


def test_d105_create_generates_uuid_pk(tmp_path):
    _fresh_db(tmp_path)
    from src.domains.mgmt.auth import grape_account_db as gdb
    ok = gdb.create_external_identity(24, "gitee", "uid-x1", external_login="u1")
    assert ok
    con = sqlite3.connect(os.environ["DEVOPS_DB_PATH"])
    row = con.execute("SELECT id FROM external_identities WHERE provider='gitee'").fetchone()
    assert row and len(row[0]) == 36 and row[0].count("-") == 4, f"主键应为 UUID36: {row}"
    ident = gdb.get_user_identities(24)
    assert any(i["provider"] == "gitee" for i in ident)
