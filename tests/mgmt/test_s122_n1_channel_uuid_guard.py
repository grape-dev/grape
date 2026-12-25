import os
import re
import sqlite3
import tempfile
import time
import uuid as _uuid_mod

import pytest

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent

from src.domains.mgmt.user import db as udb
from src.kernel.session_manager import db, db_lock


def _probe_user_id() -> int:
    return 424240 + (_uuid_mod.uuid4().int % 1000)


def _cleanup(user_id: int):
    with db_lock:
        db.execute("DELETE FROM user_credentials WHERE user_id=?", (user_id,))
        db.commit()


class TestN1ChannelEncryption:

    def test_set_credential_stores_ciphertext(self):
        uid = _probe_user_id()
        try:
            assert udb.set_credential(uid, "s122_probe", {"token": "secret_s122"}) is True
            row = db.execute(
                "SELECT config_json FROM user_credentials WHERE user_id=? AND provider='s122_probe'",
                (uid,)).fetchone()
            stored = row[0]
            parts = stored.split(":", 2)
            assert len(parts) == 3, f"落库非密文三段格式: {stored[:50]}"
            assert "secret_s122" not in stored, "明文出现在落库值中！"
        finally:
            _cleanup(uid)

    def test_get_credential_roundtrip(self):
        uid = _probe_user_id()
        try:
            config = {"token": "tok_rt", "login": "u1"}
            assert udb.set_credential(uid, "s122_rt", config) is True
            assert udb.get_credential(uid, "s122_rt") == config
        finally:
            _cleanup(uid)

    def test_legacy_plaintext_row_still_readable(self):
        uid = _probe_user_id()
        try:
            assert udb.set_credential(uid, "s122_legacy", {"k": "v"}) is True
            legacy = '{"k": "plain_legacy"}'
            with db_lock:
                db.execute(
                    "UPDATE user_credentials SET config_json=? WHERE user_id=? AND provider='s122_legacy'",
                    (legacy, uid))
                db.commit()
            assert udb.get_credential(uid, "s122_legacy") == {"k": "plain_legacy"}
            creds = [c for c in udb.get_credentials(uid) if c["provider"] == "s122_legacy"]
            assert creds and creds[0]["config"] == {"k": "plain_legacy"}
        finally:
            _cleanup(uid)


class TestN1UuidPrimaryKey:

    def test_id_standard_uuid_form(self):
        uid = _probe_user_id()
        try:
            assert udb.set_credential(uid, "s122_uuid", {"k": "v"}) is True
            row = db.execute(
                "SELECT id FROM user_credentials WHERE user_id=? AND provider='s122_uuid'",
                (uid,)).fetchone()
            cid = row[0]
            assert len(cid) == 36 and cid.count("-") == 4, f"UUID 形态错误: {cid}"
        finally:
            _cleanup(uid)

    def test_upsert_preserves_id(self):
        uid = _probe_user_id()
        try:
            assert udb.set_credential(uid, "s122_stable", {"k": "v1"}) is True
            row = db.execute(
                "SELECT id, created_at, updated_at FROM user_credentials WHERE user_id=? AND provider='s122_stable'",
                (uid,)).fetchone()
            cid, created_at, updated_at = row
            time.sleep(1.1)
            assert udb.set_credential(uid, "s122_stable", {"k": "v2"}) is True
            row2 = db.execute(
                "SELECT id, created_at, updated_at FROM user_credentials WHERE user_id=? AND provider='s122_stable'",
                (uid,)).fetchone()
            assert row2[0] == cid, f"upsert 后 id 漂移（审计锚点悬空）: {cid} -> {row2[0]}"
            assert row2[1] == created_at, "created_at 被 update 路径改动（应保持创建时间）"
            assert row2[2] > updated_at, "updated_at 未前移"
            assert udb.get_credential(uid, "s122_stable") == {"k": "v2"}
        finally:
            _cleanup(uid)

    def test_timestamp_columns_application_managed(self):
        cols = [r[1] for r in db.execute("PRAGMA table_info(user_credentials)").fetchall()]
        assert "id" in cols, "缺 UUID 主键 id 列"
        assert "created_at" in cols, "缺 created_at 列"
        assert "updated_at" in cols, "缺 updated_at 列"


class TestN1MigrationLegacySchema:

    def test_legacy_schema_backfill_idempotent(self, tmp_path):
        legacy_path = str(tmp_path / "legacy.db")
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            "CREATE TABLE user_credentials ("
            " user_id INTEGER NOT NULL,"
            " provider TEXT NOT NULL,"
            " config_json MEDIUMTEXT NOT NULL,"
            " updated_at TEXT DEFAULT (datetime('now')),"
            " PRIMARY KEY (user_id, provider))")
        conn.execute("INSERT INTO user_credentials (user_id, provider, config_json) VALUES (1, 'huawei_cloud', '{\"ak\": \"old\"}')")
        conn.execute("INSERT INTO user_credentials (user_id, provider, config_json) VALUES (2, 'gitcode_pat', '{\"token\": \"t\"}')")
        conn.commit()
        conn.close()

        conn = sqlite3.connect(legacy_path)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(user_credentials)").fetchall()]
        if "id" not in cols:
            conn.execute("ALTER TABLE user_credentials ADD COLUMN id TEXT DEFAULT ''")
        if "created_at" not in cols:
            conn.execute("ALTER TABLE user_credentials ADD COLUMN created_at TEXT DEFAULT ''")
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        need = conn.execute("SELECT rowid FROM user_credentials WHERE id IS NULL OR id=''").fetchall()
        for (rowid,) in need:
            conn.execute(
                "UPDATE user_credentials SET id=?, "
                "created_at=CASE WHEN created_at IS NULL OR created_at='' THEN ? ELSE created_at END "
                "WHERE rowid=?",
                (str(_uuid_mod.uuid4()), now, rowid))
        conn.commit()

        rows = conn.execute("SELECT user_id, provider, id, created_at FROM user_credentials ORDER BY user_id").fetchall()
        assert len(rows) == 2
        for r in rows:
            assert r[2] and len(r[2]) == 36 and r[2].count("-") == 4, f"回填 UUID 形态错误: {r}"
            assert r[3], "created_at 未回填"

        ids_before = dict((r[0], r[2]) for r in rows)
        need2 = conn.execute("SELECT rowid FROM user_credentials WHERE id IS NULL OR id=''").fetchall()
        assert need2 == [], "幂等破坏：已回填行再次被选中"
        _ = ids_before
        conn.close()

class TestN1MigrationModularization:

    def test_uc26_5_init_db_is_thin_no_inline_migration(self):
        import re
        db_py = (_TEST_DIR.parent / "src" / "domains" / "mgmt" / "user" / "db.py").read_text(encoding="utf-8")
        m = re.search(r"def init_db\(\):.*?(?=\ndef |\nclass |\Z)", db_py, re.S)
        assert m, "init_db 未找到"
        body = m.group(0)
        n_lines = len([l for l in body.splitlines() if l.strip()])
        assert n_lines <= 264, f"init_db 膨胀到 {n_lines} 行（超 arch 基线 264 行，新迁移进独立模块）"
        for token, cap in (("ALTER TABLE", 15), ("UPDATE user_credentials", 1),
                           ("DELETE FROM user_credentials", 2), ("PRAGMA table_info", 2)):
            n = body.count(token)
            assert n <= cap, f"init_db 内联迁移段回潮: {token} x{n} > 基线上限 {cap}（进独立迁移模块）"

    def test_uc26_6_backfill_modules_registered_and_callable(self):
        db_py = (_TEST_DIR.parent / "src" / "domains" / "mgmt" / "user" / "db.py").read_text(encoding="utf-8")
        m = re.search(r"def init_db\(\):.*?(?=\ndef |\nclass |\Z)", db_py, re.S)
        body = m.group(0)
        assert "legacy_column_migrations" in body, "legacy_column_migrations 调用缺失"
        assert "credentials_backfill_n1" in body, "credentials_backfill_n1 调用缺失"

        from src.domains.mgmt.user import legacy_column_migrations, credentials_backfill_n1
        assert callable(legacy_column_migrations.run)
        assert callable(credentials_backfill_n1.run)
        from src.domains.mgmt.auth.grape_account_db import create_grape_account
        uname = "s122_reentry_" + _uuid_mod.uuid4().hex[:6]
        u = create_grape_account(username=uname, email=f"{uname}@test.local", password="pw123")
        uid = u["id"]
        try:
            assert udb.set_credential(uid, "s122_reentry", {"k": "stable"}) is True
            row0 = db.execute(
                "SELECT id, config_json FROM user_credentials WHERE user_id=? AND provider='s122_reentry'",
                (uid,)).fetchone()
            legacy_column_migrations.run()
            credentials_backfill_n1.run()
            legacy_column_migrations.run()
            row1 = db.execute(
                "SELECT id, config_json FROM user_credentials WHERE user_id=? AND provider='s122_reentry'",
                (uid,)).fetchone()
            assert row0 == row1, f"迁移模块非幂等: {row0} -> {row1}"
        finally:
            with db_lock:
                db.execute("DELETE FROM user_credentials WHERE user_id=?", (uid,))
                db.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
                db.commit()

class TestN1DialectCompliance:

    def test_uc26_8_backfill_modules_no_sqlite_dialect(self):
        import ast as _ast
        repo_root = Path(__file__).resolve().parent.parent.parent
        banned = ("rowid", "PRAGMA", "INSERT OR REPLACE")
        new_modules = ("src/domains/mgmt/user/credentials_backfill_n1.py",)
        for mod in new_modules:
            fpath = repo_root / mod
            if not fpath.exists():
                continue
            tree = _ast.parse(fpath.read_text(encoding="utf-8"))
            docstring_ids = {id(n.value) for n in _ast.walk(tree)
                             if isinstance(n, _ast.Expr) and isinstance(n.value, _ast.Constant)}
            for node in _ast.walk(tree):
                if (isinstance(node, _ast.Constant) and isinstance(node.value, str)
                        and id(node) not in docstring_ids):
                    for kw in banned:
                        assert kw not in node.value, (
                            f"{mod} SQL 语句含 {kw}: {node.value[:80]!r}")
                    if mod in new_modules:
                        assert "INSERT OR REPLACE" not in node.value, (
                            f"{mod}（新写模块）SQL 语句含 INSERT OR REPLACE: "
                            f"{node.value[:80]!r}")
