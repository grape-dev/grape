import io
import os
import sqlite3
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from contextlib import contextmanager
from unittest.mock import patch

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from scripts import grape_account_recovery as recovery


class AccountRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.conn.executescript(
            """
            CREATE TABLE admin_accounts (
                id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT,
                is_super INTEGER, token_version INTEGER, created_at TEXT, last_login_at TEXT
            );
            CREATE TABLE grape_accounts (
                id TEXT PRIMARY KEY, username TEXT, email TEXT, password_hash TEXT,
                nickname TEXT, avatar_url TEXT, status INTEGER, token_version INTEGER,
                created_at TEXT, updated_at TEXT, last_login_at TEXT,
                email_verified INTEGER, email_source TEXT, email_is_placeholder INTEGER,
                created_by_oauth INTEGER
            );
            CREATE TABLE audit_logs (
                seq INTEGER, event_type TEXT, user_id TEXT, operator_id TEXT,
                ip TEXT, detail TEXT, prev_hash TEXT, curr_hash TEXT, created_at TEXT
            );
            """
        )
        from src.domains.mgmt.auth.password import hash_password

        self.conn.execute(
            "INSERT INTO admin_accounts VALUES (1, 'admin', ?, 1, 0, '', '')",
            (hash_password("admin123"),),
        )
        self.conn.execute(
            "INSERT INTO grape_accounts VALUES ('u1', 'alice', NULL, ?, '', '', 1, 0, '', '', '', 0, NULL, 1, 0)",
            (hash_password("OldPass!2026"),),
        )
        self.conn.execute(
            "INSERT INTO grape_accounts VALUES ('u2', 'bob', 'bob@example.com', ?, '', '', 1, 0, '', '', '', 1, 'user', 0, 0)",
            (hash_password("BobPass!2026"),),
        )
        self.conn.commit()

        @contextmanager
        def _reader(_domain):
            yield self.conn.cursor()

        self.patches = [
            patch("src.domains.mgmt.auth.grape_account_db._mg_db", self.conn),
            patch("src.domains.mgmt.auth.grape_account_db.db_lock", self.lock),
            patch("src.domains.mgmt.admin.db.db", self.conn),
            patch("src.domains.mgmt.admin.db.db_lock", self.lock),
            patch("src.domains.mgmt.auth.audit.db", self.conn),
            patch("src.domains.mgmt.auth.audit.db_lock", self.lock),
            patch("src.api.audit_boot.audit_enabled", return_value=False),
            patch("src.kernel.bulk_read.reader", side_effect=_reader),
            patch.object(recovery, "_invalidate_user_cache"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.conn.close()

    def _audit_rows(self):
        return self.conn.execute("SELECT event_type, user_id, operator_id, detail FROM audit_logs").fetchall()

    def test_reset_admin_password(self):
        from src.domains.mgmt.admin import db as admin_db

        result = recovery.reset_admin_password("admin", "Str0ng!Pass2026", confirm=True)
        self.assertEqual(result["username"], "admin")
        self.assertTrue(admin_db.verify_admin("admin", "Str0ng!Pass2026"))
        self.assertFalse(admin_db.verify_admin("admin", "admin123"))
        row = self.conn.execute("SELECT token_version FROM admin_accounts WHERE id=1").fetchone()
        self.assertEqual(row[0], 1)
        audits = self._audit_rows()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["event_type"], "admin_password_reset")
        self.assertEqual(audits[0]["operator_id"], "local_recovery")
        self.assertIn("local_recovery", audits[0]["detail"])

    def test_reset_user_password_without_email(self):
        from src.domains.mgmt.auth import grape_account_db

        result = recovery.reset_user_password("alice", "AliceNew!2026", confirm=True)
        self.assertEqual(result["username"], "alice")
        self.assertTrue(grape_account_db.verify_grape_account("alice", "AliceNew!2026"))
        self.assertFalse(grape_account_db.verify_grape_account("alice", "OldPass!2026"))
        row = self.conn.execute("SELECT token_version FROM grape_accounts WHERE id='u1'").fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(self._audit_rows()[0]["event_type"], "password_reset")

    def test_bind_email_for_no_email_account(self):
        from src.domains.mgmt.auth import grape_account_db

        result = recovery.bind_user_email("alice", "Alice@Example.com", confirm=True)
        self.assertEqual(result["email"], "a***@example.com")
        account = grape_account_db.get_grape_account_by_identifier("alice")
        self.assertEqual(account["email"], "alice@example.com")
        self.assertTrue(grape_account_db.has_password("u1"))
        detail = self._audit_rows()[0]["detail"]
        self.assertIn("local_recovery", detail)
        self.assertNotIn("alice@example.com", detail)

    def test_reject_noreply_email(self):
        with self.assertRaises(recovery.RecoveryError) as ctx:
            recovery.bind_user_email("alice", "alice@noreply.github.com", confirm=True)
        self.assertEqual(ctx.exception.code, "EMAIL_UNDELIVERABLE")

    def test_reject_taken_email(self):
        with self.assertRaises(recovery.RecoveryError) as ctx:
            recovery.bind_user_email("alice", "bob@example.com", confirm=True)
        self.assertEqual(ctx.exception.code, "EMAIL_TAKEN")

    def test_reject_weak_password(self):
        with self.assertRaises(recovery.RecoveryError) as ctx:
            recovery.reset_user_password("alice", "1234567", confirm=True)
        self.assertEqual(ctx.exception.code, "PASSWORD_WEAK")

    def test_reject_unknown_account(self):
        with self.assertRaises(recovery.RecoveryError) as ctx:
            recovery.bind_user_email("nobody", "nobody@example.com", confirm=True)
        self.assertEqual(ctx.exception.code, "ACCOUNT_NOT_FOUND")

    def test_confirm_required(self):
        with self.assertRaises(recovery.RecoveryError) as ctx:
            recovery.bind_user_email("alice", "alice@example.com", confirm=False)
        self.assertEqual(ctx.exception.code, "CONFIRM_REQUIRED")
        with self.assertRaises(recovery.RecoveryError) as ctx:
            recovery.reset_admin_password("admin", "Str0ng!Pass2026", confirm=False)
        self.assertEqual(ctx.exception.code, "CONFIRM_REQUIRED")

    def test_diagnose_deadlock_risk(self):
        info = recovery.diagnose_account("alice")
        self.assertFalse(info["email_deliverable"])
        self.assertTrue(info["has_password"])
        self.assertIn("高风险", info["hint"])

    def test_cli_bind_email_end_to_end(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = recovery.main(["bind-email", "--user", "alice", "--email", "alice@example.com", "--yes"])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn("a***@example.com", out.getvalue())

    def test_cli_reset_password_stdin_end_to_end(self):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO("AliceNew!2026\n")):
            with redirect_stdout(out), redirect_stderr(err):
                rc = recovery.main(["reset-password", "--user", "alice", "--password-stdin", "--yes"])
        self.assertEqual(rc, 0, err.getvalue())
        from src.domains.mgmt.auth import grape_account_db

        self.assertTrue(grape_account_db.verify_grape_account("alice", "AliceNew!2026"))

    def test_cli_without_yes_returns_2(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = recovery.main(["bind-email", "--user", "alice", "--email", "alice@example.com"])
        self.assertEqual(rc, 2)
        self.assertIn("CONFIRM_REQUIRED", err.getvalue())


if __name__ == "__main__":
    unittest.main()
