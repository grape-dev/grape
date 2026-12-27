from __future__ import annotations

import base64
import os

import pytest

from src.kernel.audit.privacy import decrypt_field, encrypt_field

os.environ.setdefault(
    "GRAPE_AUDIT_ENCRYPTION_KEY",
    base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode(),
)

_GATE_TEST = os.environ.get("GRAPE_GATE_TEST", "") == "1"
pytestmark = pytest.mark.skipif(
    not _GATE_TEST,
    reason="MySQL 演练用例：需 GRAPE_GATE_TEST=1（CI 默认无 MySQL）")


@pytest.fixture()
def scratch_db():
    from tests.mysql_gate_utils import scratch_db_connection

    def setup(c):
        c.execute("""
            CREATE TABLE audit_logs (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                operator_id VARCHAR(36) NOT NULL DEFAULT '0',
                ip VARCHAR(64) DEFAULT '',
                target_id VARCHAR(191) DEFAULT ''
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

    with scratch_db_connection("_audit_width", setup) as conn:
        yield conn


def test_audit_width_migration_mysql_is_idempotent(scratch_db, monkeypatch):
    from src.domains.mgmt.migrations.audit_sensitive_width import migrate_audit_sensitive_width
    from tests.mysql_gate_utils import compat_conn

    monkeypatch.setattr("src.api.db_setup._mysql_backend", lambda: True, raising=False)
    stats = migrate_audit_sensitive_width(conn=compat_conn(scratch_db))
    assert stats["altered"] is True
    assert stats["after"]["ip"] >= 255
    assert stats["after"]["target_id"] >= 512

    stats2 = migrate_audit_sensitive_width(conn=compat_conn(scratch_db))
    assert stats2["altered"] is False
    assert stats2["after"]["ip"] >= 255
    assert stats2["after"]["target_id"] >= 512


def test_audit_width_migration_gate_blocks_without_widening(scratch_db, monkeypatch):
    from src.api import db_setup
    from src.domains.mgmt.migrations.audit_sensitive_width import migrate_audit_sensitive_width
    from tests.mysql_gate_utils import compat_conn

    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True, raising=False)
    monkeypatch.setattr(db_setup, "_destructive_ddl", lambda *_a, **_k: False)
    with pytest.raises(RuntimeError):
        migrate_audit_sensitive_width(conn=compat_conn(scratch_db))
    with scratch_db.cursor() as c:
        c.execute(
            "SELECT COLUMN_NAME, CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='audit_logs' "
            "AND COLUMN_NAME IN ('ip','target_id','operator_id')")
        widths = dict(c.fetchall())
    assert widths == {"ip": 64, "target_id": 191, "operator_id": 36}


def test_audit_operator_width_migration_mysql_is_idempotent(scratch_db, monkeypatch):
    from src.api import db_setup
    from src.domains.mgmt.migrations.audit_sensitive_width import migrate_audit_operator_width
    from tests.mysql_gate_utils import compat_conn

    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True, raising=False)
    stats = migrate_audit_operator_width(conn=compat_conn(scratch_db))
    assert stats["altered"] is True
    assert stats["before"]["operator_id"] == 36
    assert stats["after"]["operator_id"] >= 512
    with scratch_db.cursor() as c:
        c.execute(
            "SELECT DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE, COLUMN_DEFAULT "
            "FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='audit_logs' "
            "AND COLUMN_NAME='operator_id'")
        assert c.fetchone() == ("varchar", 512, "NO", "0")

    stats2 = migrate_audit_operator_width(conn=compat_conn(scratch_db))
    assert stats2["altered"] is False
    assert stats2["after"]["operator_id"] >= 512


def test_audit_operator_width_migration_gate_blocks(scratch_db, monkeypatch):
    from src.api import db_setup
    from src.domains.mgmt.migrations.audit_sensitive_width import migrate_audit_operator_width
    from tests.mysql_gate_utils import compat_conn

    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True, raising=False)
    monkeypatch.setattr(db_setup, "_destructive_ddl", lambda *_a, **_k: False)
    with pytest.raises(RuntimeError):
        migrate_audit_operator_width(conn=compat_conn(scratch_db))
    with scratch_db.cursor() as c:
        c.execute(
            "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='audit_logs' "
            "AND COLUMN_NAME='operator_id'")
        assert c.fetchone()[0] == 36


def test_encrypted_values_write_in_mysql_strict_mode(scratch_db, monkeypatch):
    from src.api import db_setup
    from src.domains.mgmt.migrations.audit_sensitive_width import (
        migrate_audit_operator_width,
        migrate_audit_sensitive_width,
    )
    from tests.mysql_gate_utils import compat_conn

    monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True, raising=False)
    migrate_audit_sensitive_width(conn=compat_conn(scratch_db))
    migrate_audit_operator_width(conn=compat_conn(scratch_db))
    ipv6 = "0000:0000:0000:0000:0000:ffff:cb00:7100"
    target = "t" * 191
    operator = "u" * 191
    with scratch_db.cursor() as c:
        c.execute("SET SESSION sql_mode='STRICT_TRANS_TABLES'")
        c.execute("INSERT INTO audit_logs (ip, target_id, operator_id) VALUES (%s, %s, %s)",
                  (encrypt_field(ipv6), encrypt_field(target), encrypt_field(operator)))
        c.execute("SELECT ip, target_id, operator_id FROM audit_logs ORDER BY id DESC LIMIT 1")
        row = c.fetchone()
    assert decrypt_field(row[0]) == ipv6
    assert decrypt_field(row[1]) == target
    assert decrypt_field(row[2]) == operator
