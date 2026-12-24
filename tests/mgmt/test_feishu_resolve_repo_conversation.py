import os

import pytest

SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC_DIR, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock, create_conversation, join_feishu_chat


@pytest.fixture(autouse=True)
def _clear_repo_bind_cache():
    from src.domains.runtime.im.handler_async import _repo_bind_cache
    _repo_bind_cache.clear()
    yield
    _repo_bind_cache.clear()


def _seed_user(binding_repo=None, chat_id="oc_test_conv", uid=1, account="cli_test", conv_repo=None,
               conv_uid=1, no_conv=False):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id=?", (chat_id,))
        c.execute("DELETE FROM chat_conversations WHERE im_channel_id=?", (chat_id,))
        if binding_repo:
            c.execute(
                "INSERT INTO repo_im_group_binding (im_chat_id, repo_key, source, bind_by, im_app_id) "
                "VALUES (?,?,?,?,?)", (chat_id, binding_repo, "gitcode", "sender", account))
        if not no_conv and conv_repo:
            cid = create_conversation(conv_uid, conv_repo, title="任务会话")
            join_feishu_chat(chat_id, cid, conv_uid)
        db.commit()

    def _cleanup():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id=?", (chat_id,))
            c.execute("DELETE FROM chat_conversations WHERE im_channel_id=?", (chat_id,))
            db.commit()

    return _cleanup


def _resolve(text, chat_id="oc_test_conv", user_id=1, account="cli_test"):
    from src.domains.runtime.im.handler_async import resolve_repo
    return resolve_repo(text, chat_id, "sender_1", db, account=account, user_id=user_id)


class TestResolveRepoConversationFallback:
    def test_unbound_group_but_in_task_conversation_returns_conv_repo(self):
        cleanup = _seed_user(binding_repo=None, conv_repo="gitcode:test/conv-repo", uid=1, conv_uid=1)
        try:
            got = _resolve("请解答这个需求")
            assert got == "gitcode:test/conv-repo", f"应返回会话 repo，got {got}"
        finally:
            cleanup()

    def test_unbound_no_conv_still_empty(self):
        cleanup = _seed_user(binding_repo=None, no_conv=True)
        try:
            assert _resolve("请问怎么做") == ""
        finally:
            cleanup()

    def test_unbound_conv_owned_by_other_returns_empty(self):
        cleanup = _seed_user(binding_repo=None, conv_repo="gitcode:test/other-repo", uid=1, conv_uid=999)
        try:
            assert _resolve("请解答") == ""
        finally:
            cleanup()

    def test_unbound_conv_without_repo_returns_empty(self):
        from src.kernel.session_manager import create_conversation, join_feishu_chat, db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id='oc_test_conv'")
            c.execute("DELETE FROM chat_conversations WHERE im_channel_id='oc_test_conv'")
            db.commit()
        cid = create_conversation(1, repo_key="", title="无仓库会话")
        join_feishu_chat("oc_test_conv", cid, 1)
        try:
            assert _resolve("请问怎么做") == ""
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id='oc_test_conv'")
                c.execute("DELETE FROM chat_conversations WHERE im_channel_id='oc_test_conv'")
                db.commit()

    def test_bound_group_regression(self):
        cleanup = _seed_user(binding_repo="gitcode:test/bound-repo",
                             conv_repo="gitcode:test/conv-repo2", uid=1, conv_uid=1)
        try:
            got = _resolve("请问")
            assert got == "gitcode:test/bound-repo", f"群绑定优先，got {got}"
        finally:
            cleanup()

    def test_text_repo_match_still_wins(self):
        cleanup = _seed_user(binding_repo=None, no_conv=True)
        try:
            got = _resolve("请看看 test/text-repo 这个仓库")
            assert got == "test/text-repo", f"正文仓库串优先，got {got}"
        finally:
            cleanup()
