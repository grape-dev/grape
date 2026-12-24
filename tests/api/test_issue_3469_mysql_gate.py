from __future__ import annotations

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


def _compat(conn):
    from src.kernel.mysql_compat import MySQLCompatDB

    with conn.cursor() as c:
        c.execute("SELECT DATABASE()")
        name = c.fetchone()[0]
    return MySQLCompatDB(
        host=os.environ.get("GRAPE_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("GRAPE_MYSQL_PORT", "3306")),
        user=os.environ.get("GRAPE_MYSQL_USER", "root"),
        password=os.environ.get("GRAPE_MYSQL_PASSWORD", ""),
        database=name)


@pytest.fixture()
def scratch_db():
    name = os.environ.get("GRAPE_GATE_TEST_DB", "grape_gate_test") + "_i3469"
    root = _connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
        c.execute(f"CREATE DATABASE {name}")
    root.close()

    from src.domains.mgmt.schema_ddl import _GRAPE_ACCOUNTS_DDL, _VERIFICATION_CODES_DDL
    from src.kernel.mysql_compat import translate_sql

    conn = _connect(name)
    with conn.cursor() as c:
        c.execute("SET SESSION sql_mode='STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")
        for ddl in (_VERIFICATION_CODES_DDL, _GRAPE_ACCOUNTS_DDL):
            c.execute(translate_sql(ddl))
        c.execute("CREATE UNIQUE INDEX uq_active_email ON grape_accounts(email)")
        c.execute("INSERT INTO grape_accounts (id, username, email, password_hash, status) "
                  "VALUES ('u4','gone','gone@example.com','',4)")
        c.execute("INSERT INTO grape_accounts (id, username, email, password_hash, status) "
                  "VALUES ('u5','blank','','',1)")
    yield conn
    conn.close()
    root = _connect()
    with root.cursor() as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
    root.close()


def test_code_hash_column_fits_kid_prefixed_hash(scratch_db):
    with scratch_db.cursor() as c:
        c.execute(
            "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='verification_codes' "
            "AND COLUMN_NAME='code_hash'")
        width = int(c.fetchone()[0])
        assert width >= 191, f"code_hash 列宽 {width}，装不下 kid 前缀哈希"

        kid_hash = "k1:" + "a" * 64
        c.execute(
            "INSERT INTO verification_codes (email, code_hash, scene, ip, attempts, used,"
            " expires_at, created_at) VALUES (%s,%s,'register','127.0.0.1',0,0,"
            " '2099-01-01 00:00:00','2026-01-01 00:00:00')", ("a@b.com", kid_hash))
        c.execute("SELECT code_hash FROM verification_codes WHERE email='a@b.com'")
        assert c.fetchone()[0] == kid_hash, "带 kid 的哈希被截断/改写"


def test_active_email_index_converged_on_mysql(scratch_db, monkeypatch):
    import src.api.db_setup as ds
    from src.domains.mgmt.migrations.active_email_uniqueness import (
        migrate_active_email_uniqueness,
    )

    monkeypatch.setattr("src.api.db_setup._mysql_backend", lambda: True, raising=False)

    stats = migrate_active_email_uniqueness(conn=_compat(scratch_db))
    assert stats["blank_to_null"] >= 1

    with scratch_db.cursor() as c:
        c.execute("SELECT EXTRA FROM information_schema.columns "
                  "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='grape_accounts' "
                  "AND COLUMN_NAME='active_email'")
        extra = (c.fetchone() or [""])[0].upper()
        assert "STORED GENERATED" in extra

        c.execute("SELECT COLUMN_NAME FROM information_schema.statistics "
                  "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='grape_accounts' "
                  "AND INDEX_NAME='uq_active_email' ORDER BY SEQ_IN_INDEX")
        assert [r[0] for r in c.fetchall()] == ["active_email"]

        c.execute("INSERT INTO grape_accounts (id, username, email, password_hash, status) "
                  "VALUES ('u6','new1','gone@example.com','',1)")

        import pymysql
        with pytest.raises(pymysql.err.IntegrityError):
            c.execute("INSERT INTO grape_accounts (id, username, email, password_hash, status) "
                      "VALUES ('u7','new2','gone@example.com','',1)")

    stats2 = migrate_active_email_uniqueness(conn=_compat(scratch_db))
    assert stats2["created"] is False and stats2["dropped_old"] is False


def test_verification_hash_width_migration_on_mysql(scratch_db, monkeypatch):
    from src.domains.mgmt.migrations.verification_hash_width import (
        migrate_verification_hash_width,
    )

    monkeypatch.setattr("src.api.db_setup._mysql_backend", lambda: True, raising=False)

    with scratch_db.cursor() as c:
        c.execute("ALTER TABLE verification_codes MODIFY code_hash VARCHAR(64) NOT NULL")

    stats = migrate_verification_hash_width(conn=_compat(scratch_db))
    assert stats["altered"] is True and stats["after"] >= 191

    stats2 = migrate_verification_hash_width(conn=_compat(scratch_db))
    assert stats2["altered"] is False and stats2["after"] >= 191
