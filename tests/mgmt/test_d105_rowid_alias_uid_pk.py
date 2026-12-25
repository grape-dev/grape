import os, sys, sqlite3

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


def _reload_on(dbp):
    os.environ["DEVOPS_DB_PATH"] = dbp
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)


def _legacy_db(tmp_path):
    dbp = str(tmp_path / "legacy.db")
    con = sqlite3.connect(dbp)
    con.execute("""
        CREATE TABLE unified_user_mapping (
            user_id INTEGER PRIMARY KEY,
            gitcode_user TEXT DEFAULT '', gitcode_nickname TEXT DEFAULT '',
            feishu_open_id TEXT DEFAULT '', feishu_name TEXT DEFAULT '',
            app_id TEXT DEFAULT '', github_login TEXT DEFAULT '',
            dingtalk_user_id TEXT DEFAULT '',
            updated_at TEXT DEFAULT (datetime('now')))""")
    con.execute("INSERT INTO unified_user_mapping(user_id, gitcode_user, feishu_open_id) "
                "VALUES (24, 'legacy_user', 'ou_legacy')")
    con.commit(); con.close()
    _reload_on(dbp)
    from src.api import db_setup
    db_setup.init_database()
    return dbp


def test_rowid_alias_fresh_ddl_is_text_pk(tmp_path):
    dbp = str(tmp_path / "fresh.db")
    _reload_on(dbp)
    from src.api import db_setup
    db_setup.init_database()
    sql = sqlite3.connect(dbp).execute(
        "SELECT sql FROM sqlite_master WHERE name='unified_user_mapping'").fetchone()[0]
    assert "user_id TEXT PRIMARY KEY" in sql.replace("  ", " "), sql


def test_rowid_alias_migration_preserves_legacy_int_ids(tmp_path):
    dbp = _legacy_db(tmp_path)
    con = sqlite3.connect(dbp)
    sql = con.execute(
        "SELECT sql FROM sqlite_master WHERE name='unified_user_mapping'").fetchone()[0]
    assert "user_id TEXT PRIMARY KEY" in sql.replace("  ", " "), sql
    rows = con.execute("SELECT user_id, gitcode_user, feishu_open_id "
                       "FROM unified_user_mapping").fetchall()
    assert rows == [("24", "legacy_user", "ou_legacy")], rows
    con.close()


def test_rowid_alias_uuid_insert_roundtrip(tmp_path):
    dbp = _legacy_db(tmp_path)
    import uuid as _uuid
    uid = str(_uuid.uuid4())
    con = sqlite3.connect(dbp)
    con.execute("INSERT INTO unified_user_mapping (user_id, gitcode_user, feishu_open_id) "
                "VALUES (?, 'uuid_user', 'ou_uuid')", (uid,))
    con.commit()
    row = con.execute("SELECT user_id, gitcode_user FROM unified_user_mapping "
                      "WHERE gitcode_user='uuid_user'").fetchone()
    con.close()
    assert row == (uid, "uuid_user"), row


def test_rowid_alias_migration_idempotent(tmp_path):
    dbp = _legacy_db(tmp_path)
    from src.api import db_setup
    db_setup.init_database()
    con = sqlite3.connect(dbp)
    n = con.execute("SELECT COUNT(*) FROM grape_t_schema_migrations "
                    "WHERE version='202611090003'").fetchone()[0]
    rows = con.execute("SELECT user_id FROM unified_user_mapping ORDER BY user_id").fetchall()
    con.close()
    assert n >= 1
    assert rows == [("24",)], rows
