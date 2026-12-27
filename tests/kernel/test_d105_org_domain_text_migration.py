import os, sqlite3
import importlib
import logging
import pytest

from src.api.db_setup import (
    _uuid_pk_org_domain_migration,
    _ORG_ID_TABLES,
    _ORG_TEXT_COLS,
)
from src.api.uuid_pk_migration import UuidPkMigration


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


_UUID = "01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b67"


def _legacy_db(tmp_path):
    p = tmp_path / "legacy_org_domain.db"
    db = sqlite3.connect(str(p))
    c = db.cursor()
    c.execute("""
        CREATE TABLE organization (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(128) NOT NULL,
            slug VARCHAR(64) NOT NULL UNIQUE,
            owner_id INTEGER NOT NULL,
            is_personal INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        )""")
    c.execute("""
        CREATE TABLE org_member (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            org_id INTEGER NOT NULL,
            user_id VARCHAR(36) NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            invited_by INTEGER DEFAULT 0,
            UNIQUE (org_id, user_id)
        )""")
    c.execute("""
        CREATE TABLE managed_repos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_key TEXT NOT NULL,
            org_id INTEGER DEFAULT 0
        )""")
    c.execute("CREATE INDEX idx_mr_org ON managed_repos(org_id)")
    c.execute("INSERT INTO organization (name, slug, owner_id, is_personal) VALUES ('a', 'sa', 1, 1)")
    c.execute(f"INSERT INTO organization (name, slug, owner_id) VALUES ('b', 'sb', '{_UUID}')")
    c.execute("INSERT INTO org_member (org_id, user_id, invited_by) VALUES (1, '1', 0)")
    c.execute(f"INSERT INTO org_member (org_id, user_id, invited_by) VALUES ('{_UUID}', '{_UUID}', 1)")
    c.execute("INSERT INTO managed_repos (repo_key, org_id) VALUES ('g:o/r', 1)")
    c.execute("INSERT INTO managed_repos (repo_key, org_id) VALUES ('g:x/y', 0)")
    c.execute(f"INSERT INTO managed_repos (repo_key, org_id) VALUES ('g:u/v', '{_UUID}')")
    db.commit()
    return db, c


def _decl(c, table, col):
    return next(r[2] for r in c.execute(f"PRAGMA table_info({table})").fetchall()
                if r[1] == col)


def _run(conn):
    _uuid_pk_org_domain_migration().run(conn)


class TestOrgDomainTextNormalize:
    def test_mixed_types_exist_before(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        for table, col in (("organization", "id"),
                           ("organization", "owner_id"),
                           ("org_member", "org_id"),
                           ("managed_repos", "org_id")):
            types = dict(c.execute(
                f"SELECT typeof({col}), COUNT(*) FROM {table} GROUP BY 1").fetchall())
            expect = {"integer": 2} if col == "id" else (
                {"integer": 2, "text": 1} if (table, col) == ("managed_repos", "org_id")
                else {"integer": 1, "text": 1})
            assert types == expect, f"{table}.{col}: {types}"

    def test_pk_text_and_values_preserved(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        _run(db)
        db.commit()
        assert _decl(c, "organization", "id").upper() == "TEXT"
        assert _decl(c, "organization", "owner_id").upper() == "TEXT"
        ids = [r[0] for r in c.execute("SELECT id FROM organization ORDER BY id")]
        assert ids == ["1", "2"], ids
        assert all(isinstance(i, str) for i in ids)
        assert c.execute("SELECT slug FROM organization WHERE owner_id=?",
                         (_UUID,)).fetchone()[0] == "sb"
        assert c.execute("SELECT COUNT(*) FROM organization WHERE owner_id='1'").fetchone()[0] == 1
        assert _decl(c, "org_member", "org_id").upper() == "TEXT"
        assert _decl(c, "managed_repos", "org_id").upper() == "TEXT"
        assert c.execute("SELECT repo_key FROM managed_repos WHERE org_id='1' "
                         "ORDER BY repo_key").fetchall()[0][0] == "g:o/r"
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id=?",
                         (_UUID,)).fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id=?",
                         (1,)).fetchone()[0] == 1
        idx = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='managed_repos'").fetchall()}
        assert "idx_mr_org" in idx
        org_idx = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='organization'").fetchall()}
        assert "sqlite_autoindex_organization_1" in org_idx
        ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='organization'").fetchone()[0]
        assert "datetime('now')" in ddl
        member_ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='org_member'").fetchone()[0]
        assert "UNIQUE" in member_ddl.upper()

    def test_sentinel_zero_to_empty_string(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        c.execute("INSERT INTO organization (name, slug, owner_id) VALUES ('z', 'sz', 0)")
        c.execute("INSERT INTO org_member (org_id, user_id, invited_by) VALUES (0, '9', 0)")
        db.commit()
        _run(db)
        db.commit()
        assert c.execute("SELECT COUNT(*) FROM organization WHERE owner_id=''").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id=''").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM org_member WHERE org_id='' AND invited_by='' "
                         "AND user_id='9'").fetchone()[0] == 1
        for table, col in (("organization", "owner_id"),
                            ("org_member", "org_id"),
                            ("org_member", "invited_by"),
                            ("managed_repos", "org_id")):
            assert c.execute(f"SELECT COUNT(*) FROM {table} WHERE {col}='0' OR {col}=0"
                             ).fetchone()[0] == 0, f"{table}.{col} 哨兵残留"

    def test_sentinel_null_to_empty_string(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        c.execute("INSERT INTO managed_repos (repo_key, org_id) VALUES ('g:n/u', NULL)")
        db.commit()
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id IS NULL"
                         ).fetchone()[0] == 1
        _run(db)
        db.commit()
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id IS NULL"
                         ).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id='' "
                         "AND repo_key='g:n/u'").fetchone()[0] == 1

    def test_idempotent_second_run_zero_change(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        _run(db)
        db.commit()
        before = db.total_changes
        _run(db)
        db.commit()
        assert db.total_changes == before, "二次启动应零数据写入"
        total = sum(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                     for t in ("organization", "org_member", "managed_repos"))
        assert total == 7
        assert _decl(c, "organization", "id").upper() == "TEXT"
        assert _decl(c, "managed_repos", "org_id").upper() == "TEXT"

    def test_second_run_issues_no_write_statement(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        _run(db)
        db.commit()
        traced = []
        db.set_trace_callback(traced.append)
        try:
            _run(db)
            db.commit()
        finally:
            db.set_trace_callback(None)
        writes = [s for s in traced if s.strip().upper().startswith(
            ("UPDATE", "INSERT", "DELETE", "ALTER", "DROP", "CREATE"))]
        assert not writes, writes

    def test_missing_tables_and_cols_skipped(self, tmp_path):
        db = sqlite3.connect(str(tmp_path / "empty.db"))
        before = db.total_changes
        _run(db)
        db.commit()
        assert db.total_changes == before

    def test_enum_covers_org_tables(self):
        mig = _uuid_pk_org_domain_migration()
        required = {
            ("organization", "owner_id"),
            ("org_member", "org_id"), ("org_member", "invited_by"),
            ("org_invitation", "org_id"), ("org_invitation", "inviter_id"),
            ("grape_t_org_dispatch", "org_id"), ("grape_t_org_context", "org_id"),
            *[(t, "org_id") for t in _ORG_ID_TABLES],
        }
        assert set(mig.sqlite_text_affinity_cols) == required
        assert set(mig.sentinel_rewrite_cols) == required
        assert set(_ORG_TEXT_COLS) == required
        assert len(_ORG_ID_TABLES) == 13
        mysql_types = {(t, c): tgt for t, c, tgt in mig.mysql_col_types}
        for pair in (("organization", "id"), ("organization", "owner_id"),
                     ("org_member", "org_id"), ("org_member", "invited_by"),
                     ("org_invitation", "org_id"), ("org_invitation", "inviter_id")):
            assert mysql_types[pair] == "VARCHAR(36)", pair
        for t in _ORG_ID_TABLES:
            assert mysql_types[(t, "org_id")] == "TEXT", t
        for t in ("grape_t_org_dispatch", "grape_t_org_context"):
            assert mysql_types[(t, "org_id")] == "TEXT", t
        from src.api import db_setup as _ds
        assert mig.destructive_ddl_hook == _ds._destructive_ddl
        import inspect
        assert "_ensure_column(c, table, \"org_id\", \"TEXT DEFAULT ''\")" \
            in inspect.getsource(_ds._migrate_add_org_id_columns)


class TestNewCapabilitiesDefaultOff:

    def test_default_params_empty(self):
        mig = UuidPkMigration(pk_table="organization")
        assert mig.sentinel_rewrite_cols == ()
        assert mig.sqlite_text_affinity_cols == ()
        assert mig.mysql_col_types == ()
        assert mig.destructive_ddl_hook is None

    def test_default_off_no_sentinel_no_affinity(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        UuidPkMigration(pk_table="organization").run(db)
        db.commit()
        assert _decl(c, "organization", "id").upper() == "TEXT"
        assert _decl(c, "org_member", "org_id").upper() == "INTEGER"
        assert _decl(c, "managed_repos", "org_id").upper() == "INTEGER"
        assert c.execute("SELECT COUNT(*) FROM managed_repos WHERE org_id=0"
                         ).fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM org_member WHERE invited_by=0"
                         ).fetchone()[0] == 1
        assert _decl(c, "organization", "owner_id").upper() == "INTEGER"


class TestDestructiveDdlHook:

    @staticmethod
    def _declared():
        from src.api import db_setup as _ds
        cols = tuple(_ds._uuid_pk_org_domain_migration().sqlite_text_affinity_cols)
        types = tuple(_ds._uuid_pk_org_domain_migration().mysql_col_types)

        def build(hook):
            return UuidPkMigration(
                pk_table="organization",
                sqlite_text_affinity_cols=cols,
                sentinel_rewrite_cols=cols,
                mysql_col_types=types,
                destructive_ddl_hook=hook,
            )
        return build

    def test_hook_routes_rename_and_drop(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        seen = []

        def recording_hook(c_, ddl, kind_hint="cleanup"):
            seen.append((kind_hint, ddl))
            c_.execute(ddl)
            return True
        build = self._declared()
        build(recording_hook).run(db)
        db.commit()
        assert any("RENAME TO" in ddl and kind == "cleanup" for kind, ddl in seen), seen
        assert any("DROP TABLE" in ddl and kind == "cleanup" for kind, ddl in seen), seen
        assert _decl(c, "organization", "id").upper() == "TEXT"

    def test_hook_blocked_raises_and_keeps_data(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        build = self._declared()
        with pytest.raises(RuntimeError, match="门槛拦下|cleanup"):
            build(lambda c_, ddl, kind_hint="cleanup": False).run(db)
        db.rollback()
        assert _decl(c, "organization", "id").upper() == "INTEGER"
        assert c.execute("SELECT COUNT(*) FROM organization").fetchone()[0] == 2
        assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE "
                         "'%uuidmig_old%'").fetchone()[0] == 0

    def test_hook_exception_propagates(self, tmp_path):
        db, c = _legacy_db(tmp_path)
        build = self._declared()

        def exploding_hook(c_, ddl, kind_hint="cleanup"):
            raise RuntimeError("mdl timeout boom")
        with pytest.raises(RuntimeError, match="mdl timeout boom"):
            build(exploding_hook).run(db)


class TestNoZeroSentinelLiterals:

    _FILES = ("src/api/db_setup.py", "src/domains/mgmt/user/org_db.py",
              "src/api/org_context.py", "src/api/deps.py")
    _BAD = ("org_id=0", "org_id = 0", "org_id > 0", "org_id>0",
            "invited_by=0", "inviter_id=0", "owner_id=0")

    def test_no_zero_sentinel_in_sql(self):
        import re
        offenders = []
        for path in self._FILES:
            src = open(path, encoding="utf-8").read()
            for pat in self._BAD:
                for m in re.finditer(re.escape(pat), src):
                    line = src.count("\n", 0, m.start()) + 1
                    offenders.append(f"{path}:{line}: {pat}")
        assert not offenders, f"哨兵字面量 0 回潮（MySQL TEXT 列强转误匹配根因）: {offenders}"


def test_new_ddl_declares_text(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, ".")
    monkeypatch.setenv("DEVOPS_DB_PATH", str(tmp_path / "fresh.db"))
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    db_setup._migrate_add_org_id_columns()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        bad = []
        for table, col in _uuid_pk_org_domain_migration().sqlite_text_affinity_cols:
            cols = c.execute(f"PRAGMA table_info({table})").fetchall()
            if not cols:
                continue
            decl = next((r[2] or "" for r in cols if r[1] == col), None)
            if decl is None:
                continue
            elif decl.strip().upper() != "TEXT" and not decl.strip().upper().startswith("VARCHAR"):
                bad.append(f"{table}.{col}: {decl}")
        decl_id = _decl(c, "organization", "id")
        assert decl_id.strip().upper() == "TEXT", decl_id
    assert not bad, f"新 DDL 未字符串亲和化: {bad}"
    before = db.total_changes
    _uuid_pk_org_domain_migration().run(db)
    with db_lock:
        db.commit()
    assert db.total_changes == before, "全新库迁移自检应零写入"


def _mk_sqlite(tmp_path, table="runtime_credentials", org_decl="INTEGER", name="orgfn.db"):
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / name))
    conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, org_id {org_decl})")
    conn.commit()
    return conn


def _bind(monkeypatch, conn):
    from src.api import db_setup
    from src.kernel import session_manager
    monkeypatch.setattr(db_setup, "db", conn)
    monkeypatch.setattr(session_manager, "db", conn)
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "sqlite")
    return db_setup


def test_registered_fn_refuses_to_stamp_when_columns_stay_numeric(tmp_path, monkeypatch):
    from src.api import db_setup
    conn = _mk_sqlite(tmp_path)
    _bind(monkeypatch, conn)

    class _NoopMigration:
        def run(self, conn=None):
            return None

    monkeypatch.setattr(db_setup, "_uuid_pk_org_domain_migration", lambda: _NoopMigration())
    errors = []

    class _H(logging.Handler):
        def emit(self, rec):
            if rec.levelname == "ERROR":
                errors.append(rec.getMessage())

    h = _H()
    db_setup.log.addHandler(h)
    old = db_setup.log.level
    db_setup.log.setLevel(logging.INFO)
    try:
        with pytest.raises(RuntimeError) as ei:
            db_setup._fn_normalize_org_domain_text()
    finally:
        db_setup.log.removeHandler(h)
        db_setup.log.setLevel(old)
        conn.close()
    assert "runtime_credentials" in str(ei.value)
    assert errors and "仍有数值列" in errors[-1]


def test_registered_fn_stamps_after_real_conversion(tmp_path, monkeypatch):
    from src.api import db_setup
    conn = _mk_sqlite(tmp_path)
    _bind(monkeypatch, conn)
    db_setup._fn_normalize_org_domain_text()
    decl = next((r[2] for r in conn.execute("PRAGMA table_info(runtime_credentials)")
                 if r[1] == "org_id"), "")
    assert decl.strip().upper() == "TEXT", decl
    conn.close()


def test_sqlite_legacy_migration_uses_declarative_and_skips_mysql(tmp_path, monkeypatch):
    from src.api import db_setup
    conn = _mk_sqlite(tmp_path)
    _bind(monkeypatch, conn)
    db_setup._fn_normalize_org_domain_text_sqlite()
    decl = next((r[2] for r in conn.execute("PRAGMA table_info(runtime_credentials)")
                 if r[1] == "org_id"), "")
    assert decl.strip().upper() == "TEXT", decl
    conn.close()
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    conn2 = _mk_sqlite(tmp_path, name="orgfn_ms.db")
    monkeypatch.setattr(db_setup, "db", conn2)
    db_setup._fn_normalize_org_domain_text_sqlite()
    decl2 = next((r[2] for r in conn2.execute("PRAGMA table_info(runtime_credentials)")
                  if r[1] == "org_id"), "")
    assert decl2.strip().upper() == "INTEGER", decl2
    conn2.close()


class _ScriptedCursor:

    def __init__(self, table_types, column_rows=None, recheck_row=("varchar", 191)):
        self.table_types = table_types
        self.column_rows = column_rows or {}
        self.recheck_row = recheck_row
        self.sql = []
        self.executed = []
        self.rowcount = 0
        self._rows = []

    def execute(self, sql, params=None):
        norm = " ".join(sql.split())
        self.sql.append(norm)
        self.executed.append((norm, params))
        self._rows = []
        if "FROM information_schema.TABLES" in sql:
            t = (params or (None,))[0]
            tt = self.table_types.get(t)
            self._rows = [(tt,)] if tt else []
        elif "information_schema.columns" in sql and "IS_NULLABLE" in sql:
            key = tuple((params or (None, None))[:2])
            row = self.column_rows.get(key, ("YES", "int", None, "0"))
            self._rows = [row]
        elif "information_schema.columns" in sql and "CHARACTER_MAXIMUM_LENGTH" in sql:
            self._rows = [self.recheck_row]
        elif "information_schema.columns" in sql:
            self._rows = [("int",)]
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _ScriptedConn:
    def __init__(self, cursor):
        self._c = cursor

    def cursor(self):
        return self._c

    def commit(self):
        pass


def test_cross_domain_view_never_reaches_alter(monkeypatch):
    from src.api import db_setup

    cur = _ScriptedCursor({t: "VIEW" for t in db_setup._ORG_ID_TABLES})
    cur.table_types.update({"organization": "VIEW", "org_member": "VIEW",
                            "org_invitation": "VIEW"})
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    monkeypatch.setattr(db_setup, "_destructive_ddl",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("视图路径不该走到 _destructive_ddl")))
    db_setup._uuid_pk_org_domain_migration().run(_ScriptedConn(cur))
    assert cur.sql, "至少应探测过一次 TABLE_TYPE"
    assert not [s for s in cur.sql if s.upper().startswith(("ALTER", "UPDATE"))], cur.sql


def test_cleanup_gate_rejection_blocks_stamping(monkeypatch):
    from src.api import db_setup

    cur = _ScriptedCursor({t: "BASE TABLE" for t in db_setup._ORG_ID_TABLES})
    cur.table_types.update({"organization": "BASE TABLE", "org_member": "BASE TABLE",
                            "org_invitation": "BASE TABLE"})
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    monkeypatch.setattr(db_setup, "_destructive_ddl", lambda *a, **k: False)
    with pytest.raises(RuntimeError) as ei:
        db_setup._uuid_pk_org_domain_migration().run(_ScriptedConn(cur))
    assert "cleanup 门槛" in str(ei.value)
    assert not [s for s in cur.sql if s.upper().startswith(("ALTER", "UPDATE"))], cur.sql


def test_mysql_backend_dispatches_to_mysql_path(monkeypatch):
    from src.api import db_setup
    from src.kernel import mysql_compat

    seen = {}

    def _fake_mysql(self, conn):
        seen["conn"] = conn

    monkeypatch.setattr(mysql_compat, "get_db_backend", lambda: "mysql")
    monkeypatch.setattr(UuidPkMigration, "_run_mysql", _fake_mysql)
    sentinel = object()
    db_setup._uuid_pk_org_domain_migration().run(sentinel)
    assert seen["conn"] is sentinel


def test_cleanup_gate_blocks_modify_before_ddl_and_skips_stamp(monkeypatch):
    from src.api import db_setup
    from src.api.db_setup import Migration

    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    monkeypatch.setattr(db_setup, "_cleanup_gate_passed", lambda: False)

    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "int", None, None)})
    with pytest.raises(RuntimeError) as ei:
        db_setup._uuid_pk_org_domain_migration().run(_ScriptedConn(cur))
    msg = str(ei.value)
    assert "被 cleanup 门槛拦下" in msg
    assert "不盖章" in msg
    assert "仍有数值列" not in msg
    assert cur.executed, "应先做 TABLE_TYPE/列型探测"
    assert not [s for s, _ in cur.executed
                if "ALTER" in s.upper() or "MODIFY" in s.upper()], cur.sql
    for s, _ in cur.executed:
        assert s.upper().startswith("SELECT") and "information_schema" in s.lower(), s

    cur2 = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "int", None, None)})
    conn2 = _ScriptedConn(cur2)
    monkeypatch.setattr(db_setup, "db", conn2)
    registry = [Migration(
        version=db_setup._ORG_TEXT_MIGRATION_VERSION,
        name="d105-org-domain-text-normalize",
        kind="safe",
        fn=db_setup._fn_normalize_org_domain_text,
        domains=("mgmt", "runtime"),
    )]
    db_setup._run_migrations_with_conn(conn2, registry=registry, allow_legacy=False)
    stamped = [p for s, p in cur2.executed
               if s.upper().startswith("INSERT") and p
               and db_setup._ORG_TEXT_MIGRATION_VERSION in p]
    assert not stamped, f"门槛拦截后不得盖章: {stamped}"
    assert not [s for s, _ in cur2.executed
                if "ALTER" in s.upper() or "MODIFY" in s.upper()], cur2.sql

def test_mysql_explicit_varchar_shorter_than_36_is_widened(monkeypatch):
    from src.api.uuid_pk_migration import UuidPkMigration
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "varchar", 10, None)},
        recheck_row=("varchar", 36))
    UuidPkMigration(
        pk_table="organization",
        mysql_col_types=(("organization", "id", "VARCHAR(36)"),),
    ).run(_ScriptedConn(cur))
    assert [s for s in cur.sql
            if s.upper().startswith("ALTER TABLE ORGANIZATION MODIFY ID VARCHAR(36)")], cur.sql


def test_mysql_explicit_varchar_36_is_skipped(monkeypatch):
    from src.api.uuid_pk_migration import UuidPkMigration
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "varchar", 36, None)},
        recheck_row=("varchar", 36))
    UuidPkMigration(
        pk_table="organization",
        mysql_col_types=(("organization", "id", "VARCHAR(36)"),),
    ).run(_ScriptedConn(cur))
    assert not [s for s in cur.sql if s.upper().startswith("ALTER TABLE")], cur.sql


def test_undeclared_capabilities_keep_legacy_pk_criterion(tmp_path):
    db = sqlite3.connect(str(tmp_path / "legacy_bare.db"))
    c = db.cursor()
    c.execute("CREATE TABLE grape_accounts (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("INSERT INTO grape_accounts (id, name) VALUES (1, 'a')")
    db.commit()
    before = db.total_changes
    UuidPkMigration(pk_table="grape_accounts").run(db)
    db.commit()
    assert _decl(c, "grape_accounts", "id").upper() == "INTEGER"
    assert db.total_changes == before


def test_declared_capabilities_rebuild_bare_integer_pk(tmp_path):
    db = sqlite3.connect(str(tmp_path / "declared_bare.db"))
    c = db.cursor()
    c.execute("CREATE TABLE organization (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("INSERT INTO organization (id, name) VALUES (1, 'a')")
    db.commit()
    UuidPkMigration(
        pk_table="organization",
        sqlite_text_affinity_cols=(("organization", "id"),),
    ).run(db)
    db.commit()
    assert _decl(c, "organization", "id").upper() == "TEXT"
    assert c.execute("SELECT id FROM organization").fetchone()[0] == "1"


def test_mysql_hook_exception_propagates(monkeypatch):
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "int", None, None)})

    def exploding_hook(c_, ddl, kind_hint="cleanup"):
        raise RuntimeError("mdl timeout boom")

    with pytest.raises(RuntimeError, match="mdl timeout boom"):
        UuidPkMigration(
            pk_table="organization",
            mysql_col_types=(("organization", "id", "VARCHAR(36)"),),
            destructive_ddl_hook=exploding_hook,
        ).run(_ScriptedConn(cur))
    assert not [s for s in cur.sql if s.upper().startswith("ALTER")], cur.sql


def test_mysql_dangerous_ddl_falls_back_to_cleanup_gate(monkeypatch):
    from src.api import db_setup
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    seen = []

    def recording(c_, ddl, kind_hint="cleanup"):
        seen.append((kind_hint, ddl))
        c_.execute(ddl)
        return True

    monkeypatch.setattr(db_setup, "_destructive_ddl", recording)
    cur = _ScriptedCursor(
        {"organization": "BASE TABLE"},
        {("organization", "id"): ("NO", "int", None, None)},
        recheck_row=("varchar", 36))
    UuidPkMigration(
        pk_table="organization",
        mysql_col_types=(("organization", "id", "VARCHAR(36)"),),
    ).run(_ScriptedConn(cur))
    assert any(kind == "cleanup" and "MODIFY id VARCHAR(36)" in ddl
               for kind, ddl in seen), seen
