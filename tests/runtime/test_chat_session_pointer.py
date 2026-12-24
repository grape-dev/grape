import pytest

from src.api import session_store
from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _clean_sessions():
    with db_lock:
        db.cursor().execute("DELETE FROM devops_agent_session WHERE repo_key LIKE 'chat:issue400%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM devops_agent_session WHERE repo_key LIKE 'chat:issue400%'")
        db.commit()


class TestChatSessionPointer:
    def test_create_with_explicit_runtime_id(self):
        s = session_store.get_or_create_agent_session("chat:issue400_1", "chat", "opencode", runtime_id=42)
        assert s["new"] is True
        with db_lock:
            row = db.cursor().execute(
                "SELECT runtime_id FROM devops_agent_session WHERE repo_key='chat:issue400_1' AND agent_type='chat'"
            ).fetchone()
        assert row and row[0] == 42, "会话引擎指针应等于传入的 runtime_id"

    def test_existing_session_untouched(self):
        session_store.get_or_create_agent_session("chat:issue400_2", "chat", "opencode", runtime_id=42)
        s2 = session_store.get_or_create_agent_session("chat:issue400_2", "chat", "opencode", runtime_id=99)
        assert s2["new"] is False
        with db_lock:
            row = db.cursor().execute(
                "SELECT runtime_id FROM devops_agent_session WHERE repo_key='chat:issue400_2' AND agent_type='chat'"
            ).fetchone()
        assert row and row[0] == 42, "已存在会话不回写指针（与既有语义一致）"

    def test_no_runtime_id_keeps_legacy_behavior(self):
        s = session_store.get_or_create_agent_session("chat:issue400_3", "chat", "opencode")
        assert s.get("new") is True
        assert "runtime_session_id" in s
