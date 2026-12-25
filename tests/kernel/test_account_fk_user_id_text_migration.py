import os, sqlite3
import importlib
import pytest

from src.api.db_setup import (
    _normalize_account_fk_user_id_text,
    _ACCOUNT_FK_USER_ID_COLS,
)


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


_LEGACY_DDL = [
    ("binding_tickets", """
        CREATE TABLE binding_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_no TEXT NOT NULL,
            initiating_user_id INTEGER NOT NULL,
            original_user_id INTEGER NOT NULL DEFAULT 0,
            status TEXT DEFAULT 'open',
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE (ticket_no)
        )"""),
    ("chat_agent_session", """
        CREATE TABLE chat_agent_session (
            id TEXT PRIMARY KEY,
            user_id INTEGER DEFAULT 0,
            repo_key TEXT DEFAULT '',
            created_at TEXT
        )"""),
    ("issue", """
        CREATE TABLE issue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            repo_key TEXT NOT NULL,
            issue_number TEXT NOT NULL,
            scene_user_id INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        )"""),
    ("external_identities", """
        CREATE TABLE external_identities (
            id TEXT PRIMARY KEY,
            grape_user_id INTEGER NOT NULL,
            provider TEXT NOT NULL,
            external_id TEXT NOT NULL,
            UNIQUE (provider, external_id)
        )"""),
    ("user_repos", """
        CREATE TABLE user_repos (
            user_id INTEGER NOT NULL,
            repo_key TEXT NOT NULL,
            PRIMARY KEY (user_id, repo_key)
        )"""),
    ("obs_llm_usage", """
        CREATE TABLE obs_llm_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER DEFAULT 0,
            tokens INTEGER DEFAULT 0
        )"""),
]

_LEGACY_ROWS = [
    ("INSERT INTO binding_tickets (ticket_no, initiating_user_id, original_user_id) VALUES ('T1', 24, 0)"),
    ("INSERT INTO binding_tickets (ticket_no, initiating_user_id, original_user_id) VALUES ('T2', '01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67', 24)"),
    ("INSERT INTO chat_agent_session (id, user_id, repo_key) VALUES ('s1', 24, 'g:o/r')"),
    ("INSERT INTO chat_agent_session (id, user_id, repo_key) VALUES ('s2', '01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67', 'g:o/r')"),
    ("INSERT INTO issue (user_id, repo_key, issue_number) VALUES (24, 'g:o/r', '5')"),
    ("INSERT INTO issue (user_id, repo_key, issue_number) VALUES ('01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67', 'g:o/r', '6')"),
    ("INSERT INTO external_identities (id, grape_user_id, provider, external_id) VALUES ('e1', 24, 'gitcode', 'x1')"),
    ("INSERT INTO external_identities (id, grape_user_id, provider, external_id) VALUES ('e2', '01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67', 'gitcode', 'x2')"),
    ("INSERT INTO user_repos (user_id, repo_key) VALUES (24, 'g:o/r')"),
    ("INSERT INTO user_repos (user_id, repo_key) VALUES ('01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67', 'g:o/r')"),
    ("INSERT INTO obs_llm_usage (user_id, tokens) VALUES (24, 100)"),
    ("INSERT INTO obs_llm_usage (user_id, tokens) VALUES ('01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67', 200)"),
]

_UUID = "01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67"


def _legacy_db(tmp_path):
    p = tmp_path / "legacy_account_fk.db"
    db = sqlite3.connect(str(p))
    c = db.cursor()
    for _t, ddl in _LEGACY_DDL:
        c.execute(ddl)
    c.execute("CREATE INDEX idx_bt_initiator ON binding_tickets(initiating_user_id)")
    for sql in _LEGACY_ROWS:
        c.execute(sql)
    db.commit()
    return db, c


def _decl(c, table, col):
    return next(r[2] for r in c.execute(f"PRAGMA table_info({table})").fetchall()
                if r[1] == col)


class TestAccountFkUserIdTextNormalize:
    def test_mixed_types_exist_before(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        for table, col in (("binding_tickets", "initiating_user_id"),
                           ("chat_agent_session", "user_id"),
                           ("issue", "user_id"),
                           ("external_identities", "grape_user_id"),
                           ("user_repos", "user_id")):
            types = dict(c.execute(
                f"SELECT typeof({col}), COUNT(*) FROM {table} GROUP BY 1").fetchall())
            assert types == {"integer": 1, "text": 1}, f"{table}.{col}: {types}"

    def test_normalize_all_text_values_preserved(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        changed = _normalize_account_fk_user_id_text(db)
        db.commit()
        assert changed == -1
        for table, col in _ACCOUNT_FK_USER_ID_COLS:
            _cols = c.execute(f"PRAGMA table_info({table})").fetchall()
            if not _cols:
                continue
            if not any(r[1] == col for r in _cols):
                continue
            if _decl(c, table, col).upper() != "TEXT":
                raise AssertionError(f"{table}.{col} affinity not TEXT after normalize")
        for table, col in (("binding_tickets", "initiating_user_id"),
                           ("binding_tickets", "original_user_id"),
                           ("chat_agent_session", "user_id"),
                           ("issue", "user_id"),
                           ("external_identities", "grape_user_id"),
                           ("user_repos", "user_id"),
                           ("obs_llm_usage", "user_id")):
            types = dict(c.execute(
                f"SELECT typeof({col}), COUNT(*) FROM {table} GROUP BY 1").fetchall())
            assert types == {"text": 2}, f"{table}.{col}: {types}"

    def test_values_preserved_string_form(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        _normalize_account_fk_user_id_text(db)
        db.commit()
        assert c.execute("SELECT COUNT(*) FROM binding_tickets "
                         "WHERE initiating_user_id='24'").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM binding_tickets "
                         "WHERE initiating_user_id=?", (_UUID,)).fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM chat_agent_session "
                         "WHERE user_id='24'").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM issue WHERE user_id='24'").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM user_repos WHERE user_id='24'").fetchone()[0] == 1

    def test_str_param_hits_int_stored_rows(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        _normalize_account_fk_user_id_text(db)
        db.commit()
        assert c.execute("SELECT ticket_no FROM binding_tickets "
                         "WHERE initiating_user_id=? AND status!='closed'",
                         ("24",)).fetchone()[0] == "T1"
        assert c.execute("SELECT COUNT(*) FROM binding_tickets "
                         "WHERE initiating_user_id=?", (24,)).fetchone()[0] == 1

    def test_unique_and_expr_defaults_survive_rebuild(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        _normalize_account_fk_user_id_text(db)
        db.commit()
        idx = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='binding_tickets'"
        ).fetchall()}
        assert "sqlite_autoindex_binding_tickets_1" in idx
        assert "idx_bt_initiator" in idx
        try:
            c.execute("INSERT INTO binding_tickets (ticket_no, initiating_user_id, "
                      "original_user_id) VALUES ('T1', 24, 0)")
            db.commit()
            raise AssertionError("unique index lost after rebuild")
        except sqlite3.IntegrityError:
            pass
        ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='binding_tickets'"
                        ).fetchone()[0]
        assert "datetime('now')" in ddl

    def test_idempotent_second_run_zero_change(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        assert _normalize_account_fk_user_id_text(db) == -1
        db.commit()
        assert _normalize_account_fk_user_id_text(db) == 0
        db.commit()
        total = sum(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t, _ in _LEGACY_DDL)
        assert total == len(_LEGACY_ROWS)
        assert _decl(c, "issue", "user_id").upper() == "TEXT"

    def test_missing_tables_and_cols_skipped(self, tmp_path):
        db = sqlite3.connect(str(tmp_path / "empty.db"))
        assert _normalize_account_fk_user_id_text(db) == 0
        p = tmp_path / "partial.db"
        db2 = sqlite3.connect(str(p))
        c2 = db2.cursor()
        c2.execute("CREATE TABLE issue (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
                   "repo_key TEXT, issue_number TEXT)")
        c2.execute("INSERT INTO issue (user_id, repo_key, issue_number) VALUES (24, 'g:o/r', '5')")
        db2.commit()
        assert _normalize_account_fk_user_id_text(db2) == -1
        db2.commit()
        assert _decl(c2, "issue", "user_id").upper() == "TEXT"
        assert c2.execute("SELECT COUNT(*) FROM issue WHERE user_id='24'").fetchone()[0] == 1

    def test_enum_covers_required_pairs(self):
        required = {
            ("chat_agent_session", "user_id"), ("user_credentials", "user_id"),
            ("managed_repos", "host_user_id"), ("user_repos", "user_id"),
            ("agent_tasks", "user_id"), ("chat_conversations", "user_id"),
            ("feishu_onboard_task", "user_id"), ("scene_market", "source_user_id"),
            ("scene_likes", "user_id"), ("skill_likes", "user_id"),
            ("session_api_tokens", "user_id"), ("api_tokens", "user_id"),
            ("user_feedback", "user_id"), ("autopilot_subscriptions", "user_id"),
            ("org_member", "user_id"), ("org_invitation", "invitee_user_id"),
            ("audit_logs", "user_id"), ("exchange_codes", "user_id"),
            ("binding_tickets", "initiating_user_id"),
            ("binding_tickets", "original_user_id"),
            ("community_posts", "user_id"), ("community_comments", "user_id"),
            ("community_post_likes", "user_id"), ("obs_llm_usage", "user_id"),
            ("obs_llm_usage_archive", "user_id"),
            ("grape_t_credential_reveal_log", "user_id"),
            ("grape_t_credential_usage_log", "user_id"),
            ("grape_t_credential_usage_log", "initiating_actor_id"),
            ("external_identities", "grape_user_id"),
            ("issue", "user_id"), ("issue", "scene_user_id"),
            ("grape_t_patrol_findings", "owner"),
            ("issue", "release_approved_by"),
            ("takeover_sessions", "user_id"),
        }
        assert set(_ACCOUNT_FK_USER_ID_COLS) == required
        assert len(_ACCOUNT_FK_USER_ID_COLS) == 34


class Test202611091100OwnerReleaseApprovedBy:

    def test_mixed_rows_preserved_and_idempotent(self, tmp_path):
        p = tmp_path / "owner_release.db"
        db = sqlite3.connect(str(p))
        c = db.cursor()
        c.execute("""CREATE TABLE grape_t_patrol_findings (
            id TEXT PRIMARY KEY, owner INTEGER NOT NULL DEFAULT 0,
            kind TEXT NOT NULL DEFAULT 'broken_chain', status TEXT DEFAULT 'open')""")
        c.execute("""CREATE TABLE issue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            release_approved_by INTEGER DEFAULT 0,
            repo_key TEXT NOT NULL DEFAULT '', issue_number TEXT NOT NULL DEFAULT '')""")
        c.execute("INSERT INTO grape_t_patrol_findings (id, owner) VALUES ('f1', 24)")
        c.execute(f"INSERT INTO grape_t_patrol_findings (id, owner) VALUES ('f2', '{_UUID}')")
        c.execute("INSERT INTO issue (release_approved_by, repo_key, issue_number) VALUES (24, 'g:o/r', '5')")
        c.execute(f"INSERT INTO issue (release_approved_by, repo_key, issue_number) VALUES ('{_UUID}', 'g:o/r', '6')")
        db.commit()

        assert _normalize_account_fk_user_id_text(db) == -1
        db.commit()
        assert _decl(c, "grape_t_patrol_findings", "owner").upper() == "TEXT"
        assert _decl(c, "issue", "release_approved_by").upper() == "TEXT"
        assert c.execute("SELECT owner FROM grape_t_patrol_findings WHERE id='f1'").fetchone()[0] == "24"
        assert c.execute("SELECT owner FROM grape_t_patrol_findings WHERE owner=?", (_UUID,)).fetchone()[0] == _UUID
        assert c.execute("SELECT release_approved_by FROM issue WHERE release_approved_by=?", (_UUID,)).fetchone()[0] == _UUID
        assert c.execute("SELECT COUNT(*) FROM issue WHERE release_approved_by='24'").fetchone()[0] == 1

        assert _normalize_account_fk_user_id_text(db) == 0
        db.commit()
        assert _decl(c, "grape_t_patrol_findings", "owner").upper() == "TEXT"


def test_new_ddl_declares_text_for_all_enum_cols(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, ".")
    monkeypatch.setenv("DEVOPS_DB_PATH", str(tmp_path / "fresh.db"))
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        bad = []
        for table, col in _ACCOUNT_FK_USER_ID_COLS:
            cols = c.execute(f"PRAGMA table_info({table})").fetchall()
            if not cols:
                continue
            decl = next((r[2] or "" for r in cols if r[1] == col), None)
            if decl is None:
                bad.append(f"{table}.{col}: column missing")
            elif decl.strip().upper() != "TEXT" and not decl.strip().upper().startswith("VARCHAR"):
                bad.append(f"{table}.{col}: {decl}")
    assert not bad, f"新 DDL 未字符串亲和化: {bad}"
