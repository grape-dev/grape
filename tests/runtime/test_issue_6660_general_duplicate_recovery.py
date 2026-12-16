"""Issue #6660：general 会话撞唯一键的可观测事件 + 幂等恢复路径。

生产库残留旧的全列唯一索引时，general 会话插入必撞 1062（SQLite 不会复现），
这里用 `conversation_insert` 注入锁住三个契约：
  1) 撞键后用**新 cid 有界重试 1 次**，成功即返回新 id（不产生重复会话、不复用旧窗口）；
  2) 两次都撞键 → 结构化可恢复错误（code/retryable），供路由映射成非裸 500；
  3) 撞键绝不静默复用既有会话（#5444 语义不回退）。
"""
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel import session_manager as sm

USER_ID = 96660
REPO = "gitcode:owner/repo6660"
DUPLICATE_MSG = "(1062, \"Duplicate entry 'x' for key 'chat_conversations.idx_chat_conv_repo_issue'\")"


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


def _inject(monkeypatch, fail_times: int):
    """前 `fail_times` 次插入抛 1062，其余走真实插入；返回尝试过的 cid 顺序。"""
    real_exec = sm._im.exec_any
    attempts: list[str] = []

    def _exec(name, params=()):
        if name == "conversation_insert":
            attempts.append(params[0])
            if len(attempts) <= fail_times:
                raise RuntimeError(DUPLICATE_MSG)
        return real_exec(name, params)

    monkeypatch.setattr(sm._im, "exec_any", _exec)
    return attempts


def test_duplicate_retries_with_fresh_id_and_recovers(monkeypatch):
    attempts = _inject(monkeypatch, fail_times=1)
    cid = sm.create_conversation(USER_ID, REPO, title="新对话")
    assert len(attempts) == 2, "撞键后应有且仅有一次重试"
    assert attempts[0] != attempts[1], "重试必须用新 cid"
    assert cid == attempts[1]
    assert sm.get_conversation(cid)["id"] == cid


def test_persistent_duplicate_raises_structured_retryable_error(monkeypatch):
    attempts = _inject(monkeypatch, fail_times=99)
    with pytest.raises(sm.ConversationDuplicateUnresolved) as ei:
        sm.create_conversation(USER_ID, REPO, title="新对话")
    assert len(attempts) == 2, "重试上限 1 次，不得无限重试"
    err = ei.value
    assert err.retryable is True
    assert err.code == "conversation_create_conflict"
    assert err.conv_type == "general"
    # 绝不静默复用：#5444 语义——general 撞键不返回既有会话 id
    assert sm.get_user_conversations(USER_ID, repo_key=REPO) == []


def test_task_conversation_falls_back_to_business_key_without_retry(monkeypatch):
    """task 会话走业务键 get-or-create（#4183/#5444），撞键后不做第二次插入。"""
    a = sm.create_conversation(USER_ID, REPO, title="Issue #7",
                               conv_type="task", issue_number=7)
    attempts = _inject(monkeypatch, fail_times=1)
    b = sm.create_conversation(USER_ID, REPO, title="Issue #7 again",
                               conv_type="task", issue_number=7)
    assert len(attempts) == 1, "task 分支撞键后按业务键复用，不得额外重试插入"
    assert a == b