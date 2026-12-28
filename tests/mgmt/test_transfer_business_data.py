import sqlite3
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest


def _mgmt_conn():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE user_repos (user_id TEXT, repo_key TEXT, PRIMARY KEY (user_id, repo_key));
        CREATE TABLE user_feedback (id INTEGER PRIMARY KEY, user_id TEXT);
        CREATE TABLE user_credentials (
            user_id TEXT, provider TEXT, kind TEXT, config_json TEXT,
            PRIMARY KEY (user_id, provider, kind)
        );
        CREATE TABLE api_tokens (id INTEGER PRIMARY KEY, user_id TEXT);
        CREATE TABLE session_api_tokens (id INTEGER PRIMARY KEY, user_id TEXT);
        CREATE TABLE scene_likes (
            id INTEGER PRIMARY KEY, user_id TEXT, scene_id INTEGER,
            UNIQUE (user_id, scene_id)
        );
        CREATE TABLE skill_likes (
            id INTEGER PRIMARY KEY, user_id TEXT, skill_id INTEGER,
            UNIQUE (user_id, skill_id)
        );
        """
    )
    return conn


class TestTransferBusinessDataConflicts:

    def _run(self, conn, runtime=None):
        import src.domains.mgmt.auth.grape_account_db as gad

        class _Db:
            def cursor(self):
                return conn.cursor()

        fake_runtime = runtime or MagicMock()
        if runtime is None:
            fake_runtime.transfer_user_business_data.return_value = {}

        with patch.object(gad, "_mg_db", _Db()), \
                patch("src.kernel.provider.get_runtime_service", return_value=fake_runtime):
            return gad.transfer_business_data("A", "B")

    def test_unique_conflicts_merge_and_retry_is_idempotent(self):
        conn = _mgmt_conn()
        conn.executescript(
            """
            INSERT INTO user_repos VALUES ('A', 'r1'), ('A', 'r2'), ('B', 'r2');
            INSERT INTO user_credentials VALUES
                ('A', 'gitcode', 'pat', 'a-pat'),
                ('A', 'github', 'oauth', 'a-gh'),
                ('B', 'github', 'oauth', 'b-gh');
            INSERT INTO scene_likes (user_id, scene_id) VALUES ('A', 1), ('A', 2), ('B', 1);
            INSERT INTO skill_likes (user_id, skill_id) VALUES ('A', 10), ('A', 20), ('B', 10);
            INSERT INTO user_feedback (user_id) VALUES ('A');
            INSERT INTO api_tokens (user_id) VALUES ('A');
            INSERT INTO session_api_tokens (user_id) VALUES ('A');
            """
        )
        conn.commit()

        assert self._run(conn) is True
        assert conn.execute("SELECT user_id, repo_key FROM user_repos ORDER BY repo_key").fetchall() == [
            ("B", "r1"), ("B", "r2")]
        assert conn.execute(
            "SELECT user_id, provider, kind, config_json FROM user_credentials ORDER BY provider"
        ).fetchall() == [("B", "gitcode", "pat", "a-pat"), ("B", "github", "oauth", "b-gh")]
        assert conn.execute("SELECT user_id, scene_id FROM scene_likes ORDER BY scene_id").fetchall() == [
            ("B", 1), ("B", 2)]
        assert conn.execute("SELECT user_id, skill_id FROM skill_likes ORDER BY skill_id").fetchall() == [
            ("B", 10), ("B", 20)]
        assert conn.execute("SELECT COUNT(*) FROM user_feedback WHERE user_id='B'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM api_tokens WHERE user_id='B'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM session_api_tokens WHERE user_id='B'").fetchone()[0] == 1

        assert self._run(conn) is True
        assert conn.execute("SELECT COUNT(*) FROM user_credentials WHERE user_id='A'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM scene_likes WHERE user_id='A'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM skill_likes WHERE user_id='A'").fetchone()[0] == 0
        assert conn.execute(
            "SELECT config_json FROM user_credentials WHERE user_id='B' AND provider='github'"
        ).fetchone()[0] == "b-gh"

    def test_runtime_transfer_failure_returns_false(self):
        conn = _mgmt_conn()
        runtime = MagicMock()
        runtime.transfer_user_business_data.side_effect = RuntimeError("runtime down")
        assert self._run(conn, runtime=runtime) is False


def _runtime_conn():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, user_id TEXT);
        CREATE TABLE chat_agent_session (id TEXT PRIMARY KEY, user_id TEXT);
        CREATE TABLE chat_conversations (
            id TEXT PRIMARY KEY, user_id TEXT, repo_key TEXT,
            issue_number INTEGER, conv_type TEXT
        );
        CREATE UNIQUE INDEX idx_chat_conv_repo_issue ON chat_conversations
            (user_id, repo_key, issue_number, conv_type)
            WHERE issue_number > 0 AND repo_key != '' AND conv_type = 'task';
        CREATE TABLE issue (
            id INTEGER PRIMARY KEY, user_id TEXT, repo_key TEXT, issue_number INTEGER,
            parent_issue_number INTEGER DEFAULT 0, release_candidate_sha TEXT DEFAULT '',
            release_target_env TEXT DEFAULT ''
        );
        CREATE UNIQUE INDEX idx_tasks_repo_issue ON issue (repo_key, issue_number);
        """
    )
    return conn


class TestRuntimeTransferUserBusinessData:

    def _service(self, conn):
        import src.domains.contracts.local.runtime_local as rl

        @contextmanager
        def _tx(_domain):
            try:
                yield conn.cursor()
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        return rl.RuntimeServiceLocal(), rl, _tx

    def test_conflict_merge_and_idempotent_retry(self):
        conn = _runtime_conn()
        conn.executescript(
            """
            INSERT INTO agent_tasks VALUES ('t1', 'A');
            INSERT INTO chat_agent_session VALUES ('s1', 'A');
            INSERT INTO chat_conversations VALUES
                ('c1', 'A', 'repo', 5, 'task'),
                ('c2', 'A', 'repo', 5, 'general'),
                ('c3', 'B', 'repo', 5, 'task');
            INSERT INTO issue (id, user_id, repo_key, issue_number) VALUES
                (1, 'A', 'repo', 5), (2, 'A', 'repo', 6), (3, 'B', 'repo', 7);
            """
        )
        conn.commit()
        svc, rl, _tx = self._service(conn)

        with patch.object(rl.db_registry, "transaction_for", _tx):
            done = svc.transfer_user_business_data("A", "B")
            assert done["agent_tasks"] == 1
            assert done["chat_agent_session"] == 1
            assert conn.execute(
                "SELECT id, user_id, conv_type FROM chat_conversations ORDER BY id"
            ).fetchall() == [("c2", "B", "general"), ("c3", "B", "task")]
            assert conn.execute(
                "SELECT id, user_id FROM issue ORDER BY id"
            ).fetchall() == [(1, "B"), (2, "B"), (3, "B")]

            again = svc.transfer_user_business_data("A", "B")
            assert again == {"agent_tasks": 0, "chat_agent_session": 0,
                             "chat_conversations": 0, "issue": 0}
            assert conn.execute("SELECT COUNT(*) FROM chat_conversations").fetchone()[0] == 2

    def test_table_failure_rolls_back_all_runtime_tables(self):
        conn = _runtime_conn()
        conn.executescript(
            """
            INSERT INTO agent_tasks VALUES ('t1', 'A');
            INSERT INTO chat_agent_session VALUES ('s1', 'A');
            INSERT INTO issue (id, user_id, repo_key, issue_number) VALUES (1, 'A', 'repo', 5);
            CREATE TRIGGER fail_issue BEFORE UPDATE ON issue
            BEGIN SELECT RAISE(ABORT, 'issue update rejected'); END;
            """
        )
        conn.commit()
        svc, rl, _tx = self._service(conn)

        with patch.object(rl.db_registry, "transaction_for", _tx), \
                pytest.raises(sqlite3.IntegrityError):
            svc.transfer_user_business_data("A", "B")

        assert conn.execute("SELECT user_id FROM agent_tasks WHERE id='t1'").fetchone()[0] == "A"
        assert conn.execute("SELECT user_id FROM chat_agent_session WHERE id='s1'").fetchone()[0] == "A"
        assert conn.execute("SELECT user_id FROM issue WHERE id=1").fetchone()[0] == "A"


class TestTransferBindRouteOrdering:

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.auth.grape_account_db.db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_business_data")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_external_identity_in_tx")
    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    @patch("src.domains.mgmt.routes.grape_auth.get_user_identities")
    def test_business_transfer_failure_rolls_back_after_identity_transfer(
        self, mock_idents, mock_count, mock_has_pwd, mock_validate,
        mock_transfer_in_tx, mock_transfer_biz, mock_lock, mock_db,
        mock_get_account,
    ):
        from fastapi.testclient import TestClient

        from src.api.main import app
        from src.domains.mgmt.routes.grape_auth import require_jwt_only

        mock_validate.return_value = {
            "provider": "gitcode",
            "external_id": "gc_route_order",
            "external_login": "tester",
            "external_name": "Tester",
            "external_avatar": "",
            "original_user_id": 100,
        }
        mock_get_account.return_value = {"email_is_placeholder": 0, "created_by_oauth": 0}
        mock_has_pwd.return_value = True
        mock_count.return_value = 1
        mock_idents.return_value = []
        mock_transfer_in_tx.return_value = True
        mock_transfer_biz.return_value = False
        mock_db.cursor.return_value = MagicMock()
        mock_lock.__enter__.return_value = None
        mock_lock.__exit__.return_value = False

        app.dependency_overrides[require_jwt_only] = lambda: {"id": 200, "username": "b", "role": "user"}
        try:
            resp = TestClient(app).post("/api/auth/transfer-bind", json={
                "binding_ticket": "valid_ticket", "confirm": True,
            })
        finally:
            app.dependency_overrides.clear()

        assert resp.status_code == 500
        assert "业务数据转移失败" in resp.json()["detail"]["message"]
        mock_transfer_in_tx.assert_called_once()
        mock_transfer_biz.assert_called_once()
        mock_db.rollback.assert_called_once()
        mock_db.commit.assert_not_called()