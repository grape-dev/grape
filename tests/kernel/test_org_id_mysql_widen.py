import os

import pytest

_GRAPE_GATE_TEST = os.environ.get("GRAPE_GATE_TEST", "") == "1"

pytestmark = pytest.mark.skipif(
    not _GRAPE_GATE_TEST,
    reason="MySQL 演练用例：需 GRAPE_GATE_TEST=1（CI 默认无 MySQL）")


def _connect(db=None):
    import pymysql
    return pymysql.connect(
        host=os.environ.get("GRAPE_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("GRAPE_MYSQL_PORT", "3306")),
        user=os.environ.get("GRAPE_MYSQL_USER", "root"),
        password=os.environ.get("GRAPE_MYSQL_PASSWORD", "") or None,
        database=db, charset="utf8mb4", autocommit=True)


@pytest.fixture()
def scratch_db():
    import pymysql

    name = (os.environ.get("GRAPE_GATE_TEST_DB", "grape_gate_test") + "_orgtext")
    root = _connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
        c.execute(f"CREATE DATABASE {name}")
    root.close()
    conn = _connect(name)
    with conn.cursor() as c:
        c.execute("SET SESSION sql_mode='STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")
        c.execute(
            "CREATE TABLE organization (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "name VARCHAR(128) NOT NULL, slug VARCHAR(64) NOT NULL UNIQUE, "
            "owner_id INT NOT NULL) ENGINE=InnoDB")
        c.execute("INSERT INTO organization (name, slug, owner_id) VALUES ('a','a',1),('b','b',2)")
        c.execute(
            "CREATE TABLE org_member (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "org_id INT NOT NULL, user_id INT NOT NULL, invited_by INT DEFAULT 0, "
            "UNIQUE KEY uq_member (org_id, user_id)) ENGINE=InnoDB")
        c.execute("INSERT INTO org_member (org_id, user_id, invited_by) VALUES (1,7,0),(2,8,1)")
        c.execute(
            "CREATE TABLE runtime_credentials (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "token_hash VARCHAR(191) NOT NULL, name VARCHAR(191) NOT NULL, "
            "owner_name TEXT, org_id INT DEFAULT 0) ENGINE=InnoDB")
        c.execute("INSERT INTO runtime_credentials (token_hash, name, owner_name, org_id) "
                  "VALUES ('h1','c1','u1',0)")
    try:
        yield conn
    finally:
        conn.close()
        root = _connect()
        with root.cursor() as c:
            c.execute(f"DROP DATABASE IF EXISTS {name}")
        root.close()


def _col_types(conn, table):
    with conn.cursor() as c:
        c.execute(
            "SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
        return dict(c.fetchall())


def _run(conn):
    from src.api.db_setup import _uuid_pk_org_domain_migration
    _uuid_pk_org_domain_migration().run(conn)


def test_empty_sentinel_into_int_org_id_raises_1366(scratch_db):
    import pymysql
    with scratch_db.cursor() as c:
        with pytest.raises(pymysql.err.DataError) as ei:
            c.execute("INSERT INTO runtime_credentials (token_hash, name, owner_name, org_id) "
                      "VALUES ('h2','c2','u2','')")
    assert ei.value.args[0] == 1366, ei.value


def test_org_domain_migration_converts_and_is_idempotent(scratch_db, monkeypatch):
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    _run(scratch_db)

    for table, col in (("organization", "id"), ("organization", "owner_id"),
                       ("org_member", "org_id"), ("org_member", "invited_by"),
                       ("runtime_credentials", "org_id")):
        assert _col_types(scratch_db, table)[col] in (
            "text", "mediumtext", "longtext", "varchar"), (table, col)

    with scratch_db.cursor() as c:
        c.execute("SELECT id, owner_id FROM organization ORDER BY id")
        assert c.fetchall() == (("1", "1"), ("2", "2"))
        c.execute("SELECT org_id, invited_by FROM org_member ORDER BY id")
        assert c.fetchall() == (("1", ""), ("2", "1"))
        c.execute("SELECT org_id FROM runtime_credentials")
        assert c.fetchall() == (("",),)

    with scratch_db.cursor() as c:
        c.execute("INSERT INTO runtime_credentials (token_hash, name, owner_name, org_id) "
                  "VALUES ('h3','c3','u3','')")

    from src.api.uuid_pk_migration import UuidPkMigration
    traced = []
    real = UuidPkMigration._dangerous_ddl

    def spy(self, c_, ddl):
        traced.append(ddl)
        return real(self, c_, ddl)

    monkeypatch.setattr(UuidPkMigration, "_dangerous_ddl", spy)
    _run(scratch_db)
    assert not [d for d in traced if d.upper().startswith(("ALTER", "DROP"))], traced
    assert _col_types(scratch_db, "runtime_credentials")["org_id"] in (
        "text", "mediumtext", "longtext", "varchar")
    with scratch_db.cursor() as c:
        c.execute("SELECT org_id FROM runtime_credentials ORDER BY id")
        assert c.fetchall() == (("",), ("",))


def test_cross_domain_view_is_skipped_not_written(scratch_db, monkeypatch):
    from src.api.db_setup import _org_columns_not_text

    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")

    with scratch_db.cursor() as c:
        c.execute("CREATE TABLE base_events (id INT PRIMARY KEY, org_id INT)")
        c.execute("INSERT INTO base_events (id, org_id) VALUES (1, 0)")
        c.execute("CREATE VIEW events AS SELECT id, org_id FROM base_events")

    _run(scratch_db)
    with scratch_db.cursor() as c:
        c.execute("SELECT org_id FROM base_events")
        assert c.fetchall() == ((0,),)
    assert "org_id" in _col_types(scratch_db, "events")
    assert _col_types(scratch_db, "organization")["id"] in (
        "text", "mediumtext", "longtext", "varchar")

    assert not [b for b in _org_columns_not_text(scratch_db) if b[0] == "events"]

def test_mysql_varchar_shorter_than_36_is_widened(scratch_db, monkeypatch):
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "mysql")
    with scratch_db.cursor() as c:
        c.execute("ALTER TABLE organization MODIFY id VARCHAR(10) NOT NULL")
        c.execute("ALTER TABLE org_member MODIFY org_id VARCHAR(10) NOT NULL")
    _run(scratch_db)
    with scratch_db.cursor() as c:
        c.execute(
            "SELECT TABLE_NAME, COLUMN_NAME, CHARACTER_MAXIMUM_LENGTH "
            "FROM information_schema.columns WHERE TABLE_SCHEMA=DATABASE() "
            "AND ((TABLE_NAME='organization' AND COLUMN_NAME='id') "
            "  OR (TABLE_NAME='org_member' AND COLUMN_NAME='org_id'))")
        lengths = {(r[0], r[1]): r[2] for r in c.fetchall()}
        assert lengths[("organization", "id")] >= 36, lengths
        assert lengths[("org_member", "org_id")] >= 36, lengths
        c.execute("SELECT id FROM organization ORDER BY id")
        assert c.fetchall() == (("1",), ("2",))
