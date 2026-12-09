"""Issue #5444: create_conversation 对 general 会话恢复「每次新建」语义。

SQLite 本就有部分唯一索引，故「两条 general」在 SQLite 不会复现生产 1062；这里
额外用 1062 注入锁定语义：general/非 issue 任务会话命中唯一键必须显式失败，绝不再
get-or-create 复用旧 id；task（issue_number>0）仍保留防重复用。
"""
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel import session_manager as sm

USER_ID = 95444
REPO = "gitcode:owner/repo5444"


def _clean():
    with sm.db_lock:
        c = sm.db.cursor()
        c.execute("DELETE FROM chat_messages WHERE conversation_id IN "
                  "(SELECT id FROM chat_conversations WHERE user_id=?)", (USER_ID,))
        c.execute("DELETE FROM chat_conversations WHERE user_id=?", (USER_ID,))
        sm.db.commit()


def setup_function():
    _clean()


def teardown_function():
    _clean()


def test_two_general_conversations_get_distinct_ids():
    a = sm.create_conversation(USER_ID, REPO, title="新对话 A")
    b = sm.create_conversation(USER_ID, REPO, title="新对话 B")
    assert a != b
    assert sm.get_conversation(a)["conv_type"] == "general"
    assert sm.get_conversation(b)["conv_type"] == "general"


def test_task_conversation_still_get_or_create():
    a = sm.create_conversation(USER_ID, REPO, title="Issue #5",
                               conv_type="task", issue_number=5)
    b = sm.create_conversation(USER_ID, REPO, title="Issue #5 again",
                               conv_type="task", issue_number=5)
    assert a == b


def _inject_duplicate(monkeypatch):
    real_exec = sm._im.exec_any

    def _dup(name, params=()):
        if name == "conversation_insert":
            raise RuntimeError(
                "(1062, \"Duplicate entry 'x' for key "
                "'chat_conversations.idx_chat_conv_repo_issue'\")")
        return real_exec(name, params)

    monkeypatch.setattr(sm._im, "exec_any", _dup)


def test_general_duplicate_raises_instead_of_reusing(monkeypatch):
    _inject_duplicate(monkeypatch)
    with pytest.raises(sm.ConversationDuplicateUnresolved) as ei:
        sm.create_conversation(USER_ID, REPO, title="新对话")
    assert "general conversation must not be deduplicated" in str(ei.value)


def test_task_with_zero_issue_duplicate_raises(monkeypatch):
    _inject_duplicate(monkeypatch)
    with pytest.raises(sm.ConversationDuplicateUnresolved) as ei:
        sm.create_conversation(USER_ID, REPO, title="task-0",
                               conv_type="task", issue_number=0)
    assert "general conversation must not be deduplicated" in str(ei.value)