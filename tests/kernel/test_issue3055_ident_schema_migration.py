import sqlite3

import pytest

from src.api.db_setup import _fn_issue3055_ident_schema
from src.domains.runtime.migrations.issue_ident_columns import (
    CHAT_TABLE,
    ISSUE_TABLE,
    MIGRATION_NAME,
    MIGRATION_VERSION,
    UNIQUE_INDEX,
    IssueIdentColumnsMigration,
)


def _run(conn):
    return IssueIdentColumnsMigration(conn=conn).run()


def _non_owner_cls():
    from src.api import db_setup

    return db_setup._NonOwnerObject


def _make_db(tmp_path, name="issue3055.db", with_chat=True):
    db = sqlite3.connect(str(tmp_path / name))
    c = db.cursor()
    c.execute("CREATE TABLE issue (id INTEGER PRIMARY KEY AUTOINCREMENT, "
              "user_id TEXT NOT NULL DEFAULT '', repo_key TEXT NOT NULL, "
              "issue_number INTEGER NOT NULL, title TEXT DEFAULT '')")
    if with_chat:
        c.execute("CREATE TABLE chat_conversations (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "user_id INTEGER NOT NULL DEFAULT 0, repo_key TEXT DEFAULT '', "
                  "issue_number INTEGER DEFAULT 0, conv_type TEXT DEFAULT 'general')")
        c.execute("INSERT INTO chat_conversations (user_id, repo_key, issue_number, conv_type) "
                  "VALUES (1, '', 0, 'general')")
        c.execute("INSERT INTO chat_conversations (user_id, repo_key, issue_number, conv_type) "
                  "VALUES (1, 'gitee:o/r', 0, 'task')")
    c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitee:o/r', 0)")
    c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitee:o/r', 0)")
    c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitcode:o/r', 0)")
    c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitee:o/r', 'IKW28R')")
    c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitee:o/r', 28)")
    db.commit()
    return db


def _issue_rows(c):
    return dict(c.execute("SELECT id, issue_number FROM issue").fetchall())


def _index_sql(c):
    row = c.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                    (UNIQUE_INDEX,)).fetchone()
    return (row[0] or "") if row else ""


class TestZeroRowsRewrite:
    def test_zero_issue_rows_become_pr_ident(self, tmp_path):
        db = _make_db(tmp_path)
        c = db.cursor()
        report = _run(db)
        assert report["backend"] == "sqlite"
        assert report["rewritten"] == 3
        rows = _issue_rows(c)
        assert rows[1] == "pr_1" and rows[2] == "pr_2" and rows[3] == "pr_3"
        assert rows[4] == "IKW28R"
        assert rows[5] == 28
        assert c.execute("SELECT COUNT(*) FROM issue WHERE issue_number = 0").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM issue WHERE issue_number = '0'").fetchone()[0] == 0

    def test_chat_conversations_sentinel_untouched(self, tmp_path):
        db = _make_db(tmp_path)
        c = db.cursor()
        _run(db)
        got = c.execute("SELECT issue_number, typeof(issue_number), conv_type "
                        "FROM chat_conversations ORDER BY id").fetchall()
        assert got == [(0, "integer", "general"), (0, "integer", "task")]

    def test_sqlite_affinity_contract_untouched(self, tmp_path):
        db = _make_db(tmp_path)
        c = db.cursor()
        _run(db)
        decl = next(r[2] for r in c.execute("PRAGMA table_info(issue)").fetchall()
                    if r[1] == "issue_number")
        assert decl.strip().upper() == "INTEGER"
        assert c.execute("SELECT typeof(issue_number) FROM issue WHERE id=5").fetchone()[0] == "integer"


class TestUniqueIndex:
    def test_unique_index_created_when_missing(self, tmp_path):
        db = _make_db(tmp_path)
        c = db.cursor()
        report = _run(db)
        assert report["index"] == "created"
        assert "UNIQUE" in _index_sql(c).upper()
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitee:o/r', 'IKW28R')")
        db.rollback()

    def test_plain_index_upgraded_to_unique(self, tmp_path):
        db = _make_db(tmp_path)
        c = db.cursor()
        c.execute(f"CREATE INDEX {UNIQUE_INDEX} ON issue(repo_key, issue_number)")
        db.commit()
        report = _run(db)
        assert report["index"] == "created"
        assert "UNIQUE" in _index_sql(c).upper()

    def test_existing_unique_index_is_noop(self, tmp_path):
        db = _make_db(tmp_path)
        _run(db)
        report = _run(db)
        assert report["index"] == "exists"
        assert report["rewritten"] == 0


class TestIdempotency:
    def test_second_run_zero_writes(self, tmp_path):
        db = _make_db(tmp_path)
        _run(db)
        before = db.total_changes
        snapshot = _issue_rows(db.cursor())
        report2 = _run(db)
        assert report2["rewritten"] == 0
        assert report2["index"] == "exists"
        assert db.total_changes == before, "二次执行必须零写入"
        assert _issue_rows(db.cursor()) == snapshot

    def test_already_pr_rows_skipped(self, tmp_path):
        db = _make_db(tmp_path)
        c = db.cursor()
        c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitee:o/r', 'pr:99')")
        db.commit()
        row_id = c.execute("SELECT id FROM issue WHERE repo_key='gitee:o/r'").fetchone()[0]
        _run(db)
        val = c.execute("SELECT issue_number FROM issue WHERE id=?", (row_id,)).fetchone()[0]
        assert str(val) == f"pr_{row_id}" and not str(val).startswith("pr:")

    def test_legacy_pr_colon_prefix_is_normalised(self, tmp_path):
        db = _make_db(tmp_path)
        c = db.cursor()
        c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitee:o/r', 'pr:1')")
        db.commit()
        _run(db)
        assert c.execute("SELECT COUNT(*) FROM issue WHERE issue_number = 'pr:1'").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM issue WHERE issue_number = 'pr_1'").fetchone()[0] == 1


class TestFailureRaises:
    def test_duplicate_nonzero_keys_raise(self, tmp_path):
        db = _make_db(tmp_path)
        c = db.cursor()
        c.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitee:o/r', 28)")
        db.commit()
        with pytest.raises(RuntimeError) as ei:
            _run(db)
        assert UNIQUE_INDEX in str(ei.value)
        assert "UNIQUE" not in _index_sql(c).upper()


class TestOwnerDomainGuard:

    def test_missing_issue_table_is_non_owner(self, tmp_path):
        db = sqlite3.connect(str(tmp_path / "empty.db"))
        with pytest.raises(_non_owner_cls()):
            _run(db)

    def test_missing_chat_conversations_is_non_owner(self, tmp_path):
        db = _make_db(tmp_path, name="no_chat.db", with_chat=False)
        with pytest.raises(_non_owner_cls()) as ei:
            _run(db)
        assert "chat_conversations" in str(ei.value)


class _FakeCursor:

    def __init__(self, resolver):
        self._resolver = resolver
        self.statements = []
        self._rows = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        self._rows = self._resolver(sql, params, self) or []
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def executed(self, prefix):
        return [s for s, _ in self.statements if s.startswith(prefix)]


class _FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def _mysql_resolver(post_int_col=None, base_table_type="BASE TABLE"):

    def resolve(sql, params, cursor):
        if sql.startswith("SELECT 1 FROM information_schema.tables"):
            return [(1,)]
        if sql.startswith("SELECT table_type FROM information_schema.tables"):
            return [(base_table_type,)]
        if sql.startswith("SELECT TABLE_TYPE FROM information_schema.TABLES"):
            return [(base_table_type,)]
        if sql.startswith("SELECT DATABASE()"):
            return [("grape_runtime_db",)]
        if sql.startswith("SELECT IS_NULLABLE, COLUMN_DEFAULT"):
            if params[1] == CHAT_TABLE:
                return [("NO", "0")]
            return [("NO", None if params[2] != "parent_issue_number" else "0")]
        if sql.startswith(f"SELECT id, issue_number FROM {ISSUE_TABLE}"):
            return [(11, "0"), (12, "0")]
        if sql.startswith("SELECT NON_UNIQUE FROM information_schema.statistics"):
            created = bool(cursor.executed(f"CREATE UNIQUE INDEX {UNIQUE_INDEX}"))
            return [(0,)] if created else []
        if sql.startswith("SELECT DATA_TYPE FROM information_schema.columns"):
            col = params[2]
            if col == post_int_col:
                return [("int",)]
            return [("text",)] if col == "repo_key" else [("varchar",)]
        return []

    return resolve


class TestMysqlBranch:

    def test_widen_rewrite_index_order_and_shape(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
        cursor = _FakeCursor(_mysql_resolver())
        report = _run(_FakeConn(cursor))
        assert report["backend"] == "mysql"
        assert sorted(report["widened"]) == [
            "chat_conversations.issue_number",
            "issue.issue_number",
            "issue.parent_issue_number",
        ]
        assert report["rewritten"] == 2
        assert report["index"] == "created"

        stmts = [s for s, _ in cursor.statements]
        first_alter = next(i for i, s in enumerate(stmts) if s.startswith("ALTER TABLE"))
        first_update = next(i for i, s in enumerate(stmts) if s.startswith(f"UPDATE {ISSUE_TABLE}"))
        create_idx = next(i for i, s in enumerate(stmts) if s.startswith("CREATE UNIQUE INDEX"))
        assert first_alter < first_update < create_idx, stmts

        alters = cursor.executed("ALTER TABLE")
        assert any(s.endswith("MODIFY `issue_number` VARCHAR(191) NOT NULL, "
                              "ALGORITHM=COPY, LOCK=SHARED") for s in alters), alters
        assert not any("ALGORITHM=INPLACE" in s for s in alters), alters
        assert any("`chat_conversations` MODIFY `issue_number` VARCHAR(191) NOT NULL "
                   "DEFAULT '0', ALGORITHM=COPY" in s for s in alters), alters
        create = cursor.executed(f"CREATE UNIQUE INDEX {UNIQUE_INDEX}")[0]
        assert "`repo_key`(191)" in create and "`issue_number`" in create, create
        assert len(cursor.executed("SELECT DATA_TYPE FROM information_schema.columns")) >= 3

    def test_postcheck_raises_when_column_still_int(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
        cursor = _FakeCursor(_mysql_resolver(post_int_col="issue_number"))
        with pytest.raises(RuntimeError) as ei:
            _run(_FakeConn(cursor))
        assert "仍为 int" in str(ei.value)

    def test_view_is_non_owner(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
        cursor = _FakeCursor(_mysql_resolver(base_table_type="VIEW"))
        with pytest.raises(_non_owner_cls()):
            _run(_FakeConn(cursor))
        assert not cursor.executed("ALTER TABLE")
        assert not cursor.executed("CREATE UNIQUE INDEX")

    def test_existing_unique_index_and_pr_rows_are_noop(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")

        def resolver(sql, params, cursor):
            if sql.startswith("SELECT IS_NULLABLE, COLUMN_DEFAULT"):
                return []
            if sql.startswith(f"SELECT id, issue_number FROM {ISSUE_TABLE}"):
                return [(21, "pr_21")]
            if sql.startswith("SELECT NON_UNIQUE FROM information_schema.statistics"):
                return [(0,)]
            return _mysql_resolver()(sql, params, cursor)

        cursor = _FakeCursor(resolver)
        report = _run(_FakeConn(cursor))
        assert report["widened"] == []
        assert report["rewritten"] == 0
        assert report["index"] == "exists"
        assert not cursor.executed("ALTER TABLE")
        assert not cursor.executed("UPDATE issue")
        assert not cursor.executed("CREATE UNIQUE INDEX")


class TestRegistration:
    def test_registered_once_with_backfill_kind(self):
        from src.api import db_setup as ds

        current_fn = ds._fn_issue3055_ident_schema
        assert _fn_issue3055_ident_schema.__name__ == current_fn.__name__
        regs = [m for m in ds._MIGRATIONS if m.version == MIGRATION_VERSION]
        assert len(regs) == 1, f"版本号必须恰好注册一次: {[m.name for m in regs]}"
        mig = regs[0]
        assert mig.name == MIGRATION_NAME == "issue3055-issue-ident-schema"
        assert mig.kind == "backfill"
        assert mig.fn is current_fn
        versions = [m.version for m in ds._MIGRATIONS]
        assert versions.count(MIGRATION_VERSION) == 1
        assert max(versions) >= MIGRATION_VERSION

    def test_version_literal_matches_module_constant(self):
        import ast
        import pathlib

        src = (pathlib.Path(__file__).resolve().parents[2] / "src" / "api" / "db_setup.py").read_text(
            encoding="utf-8")
        tree = ast.parse(src)
        found = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "register_migration"):
                kw = {k.arg: k.value for k in node.keywords}
                if "fn" in kw and getattr(kw["fn"], "id", "") == "_fn_issue3055_ident_schema":
                    found.append((ast.literal_eval(kw["version"]), ast.literal_eval(kw["name"])))
        assert found == [(MIGRATION_VERSION, MIGRATION_NAME)], f"注册字面量与实现常量漂移: {found}"
