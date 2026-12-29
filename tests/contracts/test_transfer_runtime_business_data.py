import sqlite3
from contextlib import contextmanager
from unittest.mock import patch

import pytest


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


