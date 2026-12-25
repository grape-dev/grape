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
    import src.domains.mgmt.user.db as user_db
    importlib.reload(user_db)
    for mod_name in ("src.domains.mgmt.auth.grape_account_db", "src.domains.mgmt.admin.db",
                     "src.domains.mgmt.user.org_db", "src.kernel.persistence.repositories",
                     "src.kernel.persistence.credential_usage_log", "src.api.deps"):
        try:
            importlib.reload(importlib.import_module(mod_name))
        except Exception:
            pass


def _rebind(mod_name):
    return importlib.reload(importlib.import_module(mod_name))


def _fresh_db(tmp_path, name="t.db"):
    dbp = str(tmp_path / name)
    os.environ["DEVOPS_DB_PATH"] = dbp
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    return dbp


def _legacy_db(tmp_path, name="legacy.db"):
    dbp = str(tmp_path / name)
    con = sqlite3.connect(dbp)
    con.execute("""
        CREATE TABLE grape_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username VARCHAR(64) NOT NULL UNIQUE,
            email VARCHAR(255) DEFAULT NULL,
            email_source VARCHAR(16) DEFAULT NULL,
            password_hash TEXT NOT NULL DEFAULT '',
            nickname VARCHAR(128) DEFAULT '',
            avatar_url VARCHAR(512) DEFAULT '',
            status INTEGER DEFAULT 1,
            token_version INTEGER DEFAULT 0,
            email_verified INTEGER DEFAULT 0,
            email_is_placeholder INTEGER DEFAULT 0,
            created_by_oauth INTEGER DEFAULT 0,
            last_active_at TEXT DEFAULT NULL,
            last_login_at TEXT DEFAULT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )""")
    con.execute("INSERT INTO grape_accounts(id, username, status, token_version) "
                "VALUES (24, 'legacy_user', 1, 0)")
    con.commit()
    con.close()
    return dbp


def test_batch2_fresh_ddl_is_text_pk(tmp_path):
    dbp = _fresh_db(tmp_path)
    sql = sqlite3.connect(dbp).execute(
        "SELECT sql FROM sqlite_master WHERE name='grape_accounts'").fetchone()[0]
    assert "TEXT PRIMARY KEY" in sql.upper().replace("  ", " ")
    assert "AUTOINCREMENT" not in sql


def test_batch2_migration_stringifies_legacy_ids(tmp_path):
    dbp = _legacy_db(tmp_path)
    os.environ["DEVOPS_DB_PATH"] = dbp
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    con = sqlite3.connect(dbp)
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name='grape_accounts'").fetchone()[0]
    assert "AUTOINCREMENT" not in sql
    row = con.execute("SELECT id, username, status FROM grape_accounts").fetchone()
    assert row == ("24", "legacy_user", 1), f"老值字符串化保留: {row}"


def test_batch2_migration_idempotent(tmp_path):
    dbp = _legacy_db(tmp_path)
    os.environ["DEVOPS_DB_PATH"] = dbp
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    n0 = sqlite3.connect(dbp).execute("SELECT COUNT(*) FROM grape_accounts").fetchone()[0]
    db_setup.init_database()
    con = sqlite3.connect(dbp)
    assert con.execute("SELECT COUNT(*) FROM grape_accounts").fetchone()[0] == n0
    assert con.execute("SELECT COUNT(*) FROM grape_t_schema_migrations "
                       "WHERE version='202611120003'").fetchone()[0] >= 1


def test_batch2_create_account_returns_uuid36(tmp_path):
    _fresh_db(tmp_path)
    gdb = _rebind("src.domains.mgmt.auth.grape_account_db")
    a = gdb.create_grape_account("u1", "u1@test.local", "pw123456")
    assert a and len(a["id"]) == 36 and a["id"].count("-") == 4, f"密码注册应返回 UUID36: {a}"
    import uuid as _u
    if hasattr(_u, "uuid7"):
        assert a["id"][14] == "7", f"新装库主键应为 UUIDv7（version 位=7）: {a['id']}"
    b = gdb.create_grape_account_oauth("u2", provider="gitee")
    assert b and len(b["id"]) == 36 and b["id"].count("-") == 4, f"OAuth 注册应返回 UUID36: {b}"
    got = gdb.get_grape_account_by_id(a["id"])
    assert got and got["username"] == "u1"


def test_batch2_legacy_int_sub_jwt_authenticates(tmp_path):
    dbp = _legacy_db(tmp_path)
    os.environ["DEVOPS_DB_PATH"] = dbp
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    gdb_mod = _rebind("src.domains.mgmt.auth.grape_account_db")
    jwt_utils = _rebind("src.kernel.auth_sdk.jwt_utils")
    deps = _rebind("src.api.deps")
    ver = gdb_mod.get_status_and_token_version("24")[1]
    token = jwt_utils.create_access_token(24, "legacy_user", ver)
    user = deps.get_current_user(f"Bearer {token}")
    assert user["id"] == "24", f"老 int sub 应命中字符串化老账号: {user}"
    assert user["username"] == "legacy_user"


def test_batch2_ownership_str_int_compat(tmp_path):
    dbp = _legacy_db(tmp_path)
    os.environ["DEVOPS_DB_PATH"] = dbp
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    gdb_mod = _rebind("src.domains.mgmt.auth.grape_account_db")
    jwt_utils = _rebind("src.kernel.auth_sdk.jwt_utils")
    deps = _rebind("src.api.deps")
    from src.kernel.session_manager import db as smdb, db_lock as smdl
    with smdl:
        smdb.cursor().execute(
            "INSERT INTO chat_conversations (id, user_id, agent_session_id, runtime_session_id, "
            "repo_key, im_channel_id, title, status, conv_type) VALUES (?,?,?,?,?,?,?,?,?)",
            ("conv-legacy-1", 24, "", "", "gitee:o/r", "", "存量会话", "active", "general"))
        smdb.cursor().execute(
            "INSERT INTO chat_messages (conversation_id, role, content, created_at) "
            "VALUES (?,?,?,datetime('now'))", ("conv-legacy-1", "user", "hello"))
        smdb.commit()
    ver = gdb_mod.get_status_and_token_version("24")[1]
    token = jwt_utils.create_access_token(24, "legacy_user", ver)
    user = deps.get_current_user(f"Bearer {token}")
    chat_routes = _rebind("src.domains.runtime.routes.chat")
    conv = chat_routes.get_conversation("conv-legacy-1")
    assert conv is not None
    assert str(conv["user_id"] or "") == str(user["id"] or "")


def test_batch2_user_id_column_accepts_uuid_roundtrip(tmp_path):
    _fresh_db(tmp_path)
    user_db = _rebind("src.domains.mgmt.user.db")
    uid = str(_uuid.uuid4())
    user_db.save_user_repos(uid, [{"repo_key": "gitcode:o/r", "full_name": "o/r",
                                   "repo_owner": "o", "repo_name": "r"}])
    rows = user_db.get_user_repos(uid)
    assert any(r["repo_key"] == "gitcode:o/r" for r in rows)
