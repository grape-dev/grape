import os
import re
import sqlite3
import time
from unittest.mock import patch, MagicMock

import pytest

os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")



class TestDerivedTableSQLText:

    def _read(self, rel):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", rel), encoding="utf-8") as f:
            return f.read()

    def _sql_literals(self, src):
        import io as _io
        import tokenize as _tok

        out = []
        toks = list(_tok.generate_tokens(_io.StringIO(src).readline))
        buf = None
        in_fstr = 0

        def _flush():
            nonlocal buf
            if buf is not None:
                out.append(" ".join(buf.split()))
                buf = None

        for t in toks:
            if t.type == getattr(_tok, "FSTRING_START", -1):
                in_fstr += 1
                buf = buf
            elif t.type == getattr(_tok, "FSTRING_MIDDLE", -1):
                buf = (buf or "") + t.string
            elif t.type == getattr(_tok, "FSTRING_END", -1):
                in_fstr -= 1
            elif t.type == _tok.STRING:
                m = re.match(r"^[a-zA-Z]*('''|\"\"\"|'|\")((?:\\.|(?!\1).)*)\1", t.string, re.S)
                if m:
                    buf = (buf or "") + m.group(2)
            elif in_fstr > 0:
                buf = (buf or "") + t.string
                continue
            elif t.type in (_tok.NL, _tok.NEWLINE, _tok.INDENT, _tok.DEDENT, _tok.COMMENT):
                continue
            else:
                if buf is not None:
                    out.append(" ".join(buf.split()))
                    buf = None
        if buf is not None:
            out.append(" ".join(buf.split()))
        return out

    def _assert_no_direct_same_table_subquery(self, src, table_pattern):
        tgt = re.compile(r"^\s*(?:UPDATE|DELETE\s+FROM)\s+" + table_pattern + r"(?![\w}])", re.I)
        finder = re.compile(
            r"(?:NOT\s+)?IN\s*\(\s*SELECT[^()]*?\bFROM\s+(?P<q>[`(]?\s*)(?P<tbl>" + table_pattern + r")(?![\w}])",
            re.I)
        checked = 0
        for lit in self._sql_literals(src):
            if not (tgt.search(lit) and "IN (" in lit):
                continue
            checked += 1
            for m in finder.finditer(lit):
                if m.group("q").strip() == "(":
                    continue
                raise AssertionError(f"存在直接同表子查询（MySQL 1093 形态）: {lit[:140]}")
        assert checked >= 1, f"未找到 {table_pattern} 的 IN 子查询语句（断言失效）"

    def test_transfer_business_data_derived_table(self):
        src = self._read("src/domains/mgmt/auth/grape_account_db.py")
        lits = self._sql_literals(src)
        joined = " || ".join(lits)
        assert "NOT IN (SELECT repo_key FROM (SELECT repo_key FROM" in joined, \
            "UPDATE 分支缺少派生表包裹"
        assert "repo_key IN (SELECT repo_key FROM (SELECT repo_key FROM" in joined, \
            "DELETE 分支缺少派生表包裹"
        self._assert_no_direct_same_table_subquery(src, r"(?:\{table\}|user_repos)")

    def test_latency_cleanup_derived_table(self):
        src = self._read("src/domains/insight/routes/latency.py")
        joined = " || ".join(self._sql_literals(src))
        assert "id IN (SELECT id FROM (SELECT id FROM api_latency_log" in joined, \
            "latency 清理缺少派生表包裹"
        self._assert_no_direct_same_table_subquery(src, "api_latency_log")

    def test_table_maintenance_derived_table(self):
        src = self._read("src/domains/runtime/engine/table_maintenance.py")
        joined = " || ".join(self._sql_literals(src))
        assert "id IN (SELECT id FROM (SELECT id FROM task_messages" in joined
        self._assert_no_direct_same_table_subquery(src, "task_messages")



class TestTransferUserReposSqlite:

    def _setup_db(self):
        conn = sqlite3.connect(":memory:")
        c = conn.cursor()
        c.execute(
            "CREATE TABLE user_repos (user_id INTEGER, repo_key TEXT, is_admin INTEGER, "
            "PRIMARY KEY (user_id, repo_key))"
        )
        c.executemany(
            "INSERT INTO user_repos (user_id, repo_key, is_admin) VALUES (?,?,?)",
            [(1, "gitcode:o/r-a", 1), (1, "gitcode:o/r-b", 1), (2, "gitcode:o/r-b", 1)],
        )
        conn.commit()
        return conn

    def _run_transfer_sqls(self, conn, table="user_repos", col="user_id"):
        c = conn.cursor()
        to_user_id, from_user_id = 2, 1
        c.execute(
            f"UPDATE {table} SET {col}=? "
            f"WHERE {col}=? AND repo_key NOT IN "
            f"(SELECT repo_key FROM (SELECT repo_key FROM {table} WHERE {col}=?) t)",
            (to_user_id, from_user_id, to_user_id),
        )
        c.execute(
            f"DELETE FROM {table} WHERE {col}=? AND repo_key IN "
            f"(SELECT repo_key FROM (SELECT repo_key FROM {table} WHERE {col}=?) t)",
            (from_user_id, to_user_id),
        )
        conn.commit()

    def test_transfer_semantics_sqlite(self):
        conn = self._setup_db()
        self._run_transfer_sqls(conn)
        rows = sorted(conn.execute(
            "SELECT user_id, repo_key FROM user_repos").fetchall())
        assert rows == [(2, "gitcode:o/r-a"), (2, "gitcode:o/r-b")], rows
        conn.close()

    def test_transfer_no_conflict_all_moved(self):
        conn = self._setup_db()
        conn.execute("DELETE FROM user_repos WHERE user_id=2 AND repo_key='gitcode:o/r-b'")
        conn.commit()
        self._run_transfer_sqls(conn)
        rows = sorted(conn.execute(
            "SELECT user_id, repo_key FROM user_repos").fetchall())
        assert rows == [(2, "gitcode:o/r-a"), (2, "gitcode:o/r-b")], rows
        conn.close()

    def test_transfer_empty_source_noop(self):
        conn = self._setup_db()
        conn.execute("DELETE FROM user_repos WHERE user_id=1")
        conn.commit()
        self._run_transfer_sqls(conn)
        rows = conn.execute(
            "SELECT user_id, repo_key FROM user_repos").fetchall()
        assert rows == [(2, "gitcode:o/r-b")], rows
        conn.close()

    def test_latency_trim_sqlite(self):
        conn = sqlite3.connect(":memory:")
        c = conn.cursor()
        c.execute("CREATE TABLE api_latency_log (id INTEGER PRIMARY KEY, created_at TEXT)")
        c.executemany(
            "INSERT INTO api_latency_log (created_at) VALUES (?)",
            [(f"2026-10-{d:02d} 00:00:00",) for d in range(1, 8)],
        )
        conn.commit()
        excess = 7 - 5
        c.execute(
            f"DELETE FROM api_latency_log WHERE id IN "
            f"(SELECT id FROM (SELECT id FROM api_latency_log ORDER BY id ASC LIMIT {excess}) t)"
        )
        conn.commit()
        ids = [r[0] for r in conn.execute("SELECT id FROM api_latency_log ORDER BY id")]
        assert ids == [3, 4, 5, 6, 7], ids
        conn.close()



class TestTicketTwoPhase:

    def _save_ticket(self, initiating_user_id=300, original_user_id=299):
        from src.domains.mgmt.auth.grape_account_db import save_binding_ticket
        ticket = save_binding_ticket(
            initiating_user_id=initiating_user_id,
            provider="gitcode",
            external_id="gc_issue376",
            external_login="user376",
            original_user_id=original_user_id,
        )
        assert ticket is not None
        return ticket

    def test_validate_without_consume_keeps_ticket(self):
        from src.domains.mgmt.auth.grape_account_db import validate_binding_ticket
        ticket = self._save_ticket()
        d1 = validate_binding_ticket(ticket, 300, consume=False)
        assert d1 is not None and d1["external_id"] == "gc_issue376"
        d2 = validate_binding_ticket(ticket, 300, consume=False)
        assert d2 is not None, "consume=False 不应删除票据"

    def test_consume_binding_ticket_deletes(self):
        from src.domains.mgmt.auth.grape_account_db import validate_binding_ticket, consume_binding_ticket
        ticket = self._save_ticket(initiating_user_id=301, original_user_id=299)
        assert validate_binding_ticket(ticket, 301, consume=False) is not None
        assert consume_binding_ticket(ticket) is True
        assert validate_binding_ticket(ticket, 301, consume=False) is None

    def test_consume_nonexistent_ticket_returns_false(self):
        from src.domains.mgmt.auth.grape_account_db import consume_binding_ticket
        assert consume_binding_ticket("nonexistent_issue376") is False

    def test_validate_default_consume_still_works(self):
        from src.domains.mgmt.auth.grape_account_db import validate_binding_ticket
        ticket = self._save_ticket(initiating_user_id=302, original_user_id=299)
        assert validate_binding_ticket(ticket, 302) is not None
        assert validate_binding_ticket(ticket, 302) is None

    def test_validate_user_mismatch_no_consume(self):
        from src.domains.mgmt.auth.grape_account_db import validate_binding_ticket
        ticket = self._save_ticket(initiating_user_id=303)
        assert validate_binding_ticket(ticket, 999, consume=False) is None
        assert validate_binding_ticket(ticket, 303, consume=False) is not None



_VALID_TICKET_DATA = {
    "provider": "gitcode",
    "external_id": "gc_123",
    "external_login": "testuser",
    "external_name": "Test",
    "external_avatar": "",
    "original_user_id": 100,
}


class TestTransferBindRetry:

    def _make_client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.mgmt.routes.grape_auth import require_jwt_only
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM external_identities WHERE grape_user_id=400")
            c.execute("DELETE FROM grape_accounts WHERE id=400")
            db.commit()

        mock_user = {"id": 400, "username": "user_376", "role": "user"}
        app.dependency_overrides[require_jwt_only] = lambda: mock_user
        return TestClient(app)

    def _real_ticket(self):
        from src.domains.mgmt.auth.grape_account_db import save_binding_ticket
        ticket = save_binding_ticket(
            initiating_user_id=400,
            provider="gitcode",
            external_id="gc_123",
            original_user_id=100,
        )
        assert ticket is not None
        return ticket

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_business_data")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_external_identity_in_tx")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    @patch("src.domains.mgmt.routes.grape_auth.get_user_identities")
    @patch("src.domains.mgmt.routes.grape_auth.auth_audit")
    @patch("src.domains.mgmt.routes.grape_auth._clear_user_repos_cache")
    def test_failure_then_retry_same_ticket(
        self, mock_clear, mock_audit, mock_idents, mock_count, mock_has_pwd,
        mock_transfer_in_tx, mock_transfer_biz, mock_get_account,
    ):
        from src.domains.mgmt.auth.grape_account_db import validate_binding_ticket, consume_binding_ticket

        mock_get_account.return_value = {"email_is_placeholder": 1, "created_by_oauth": 1}
        mock_has_pwd.return_value = False
        mock_count.return_value = 1
        mock_idents.return_value = []
        mock_transfer_in_tx.return_value = True
        mock_audit.log_audit = MagicMock()
        mock_clear.return_value = None

        client = self._make_client()
        ticket = self._real_ticket()

        mock_transfer_biz.return_value = False
        resp1 = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": ticket, "confirm": True,
        })
        assert resp1.status_code == 500, resp1.text

        still = validate_binding_ticket(ticket, 400, consume=False)
        assert still is not None, "失败路径票据被连带作废（Issue #376 未修复）"

        mock_transfer_biz.return_value = True
        resp2 = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": ticket, "confirm": True,
        })
        assert resp2.status_code == 200, resp2.text
        assert "转移成功" in resp2.json()["message"]

        assert validate_binding_ticket(ticket, 400, consume=False) is None

        from src.api.main import app
        app.dependency_overrides.clear()

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_business_data")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_external_identity_in_tx")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    @patch("src.domains.mgmt.routes.grape_auth.get_user_identities")
    @patch("src.domains.mgmt.routes.grape_auth.auth_audit")
    @patch("src.domains.mgmt.routes.grape_auth._clear_user_repos_cache")
    def test_success_consumes_ticket_no_replay(
        self, mock_clear, mock_audit, mock_idents, mock_count, mock_has_pwd,
        mock_transfer_in_tx, mock_transfer_biz, mock_get_account,
    ):
        mock_get_account.return_value = {"email_is_placeholder": 1, "created_by_oauth": 1}
        mock_has_pwd.return_value = False
        mock_count.return_value = 1
        mock_idents.return_value = []
        mock_transfer_biz.return_value = True
        mock_transfer_in_tx.return_value = True
        mock_audit.log_audit = MagicMock()
        mock_clear.return_value = None

        client = self._make_client()
        ticket = self._real_ticket()

        resp1 = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": ticket, "confirm": True,
        })
        assert resp1.status_code == 200, resp1.text

        resp2 = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": ticket, "confirm": True,
        })
        assert resp2.status_code == 410, resp2.text

        from src.api.main import app
        app.dependency_overrides.clear()



class TestTranslateSqlNo1093:

    def _assert_no_direct_same_table(self, sql, tbl):
        import src.kernel.mysql_compat as mc
        out = mc.translate_sql(sql)
        direct = re.search(
            rf"IN\s*\(\s*SELECT[^()]*?\bFROM\s+{re.escape(tbl)}\b", out, re.I)
        assert direct is None, f"翻译后仍有同表子查询直接形态: {out}"

    def test_transfer_update_sql_translated(self):
        sql = (
            "UPDATE user_repos SET user_id=? "
            "WHERE user_id=? AND repo_key NOT IN "
            "(SELECT repo_key FROM (SELECT repo_key FROM user_repos WHERE user_id=?) t)"
        )
        self._assert_no_direct_same_table(sql, "user_repos")

    def test_transfer_delete_sql_translated(self):
        sql = (
            "DELETE FROM user_repos WHERE user_id=? AND repo_key IN "
            "(SELECT repo_key FROM (SELECT repo_key FROM user_repos WHERE user_id=?) t)"
        )
        self._assert_no_direct_same_table(sql, "user_repos")

    def test_latency_trim_sql_translated(self):
        sql = (
            "DELETE FROM api_latency_log WHERE id IN "
            "(SELECT id FROM (SELECT id FROM api_latency_log ORDER BY id ASC LIMIT 5) t)"
        )
        self._assert_no_direct_same_table(sql, "api_latency_log")

    def test_placeholder_translation_unchanged(self):
        import src.kernel.mysql_compat as mc
        sql = (
            "UPDATE user_repos SET user_id=? "
            "WHERE user_id=? AND repo_key NOT IN "
            "(SELECT repo_key FROM (SELECT repo_key FROM user_repos WHERE user_id=?) t)"
        )
        out = mc.translate_sql(sql)
        assert out.count("%s") == 3, out
