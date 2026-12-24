import pytest
import os
import sys
import json
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import sqlite3

from src.kernel.session_manager import db, db_lock
from src.domains.runtime import event_store

GROUP_CHAT = "oc_test_repo_align"
GROUP_BOUND = "gitcode:Jason7602/devops-bot"
TASK_CONV_ID = "conv_task_align"
TASK_REPO = "gitcode:Jason7602/hello-calculator-11"
USER = 2


@pytest.fixture(autouse=True)
def _cleanup():
    with db_lock:
        c = db.cursor()
        for t in ("chat_conversations", "repo_im_group_binding"):
            try:
                chk = c.execute("PRAGMA table_info(%s)" % t).fetchall()
                has_im = any(r[1] == "im_channel_id" for r in chk)
                has_bind = any(r[1] == "im_chat_id" for r in chk)
                if t == "chat_conversations" and has_im:
                    c.execute(f"DELETE FROM {t} WHERE im_channel_id=? OR id LIKE 'conv_task%'", (GROUP_CHAT,))
                elif t == "repo_im_group_binding" and has_bind:
                    c.execute(f"DELETE FROM {t} WHERE im_chat_id=?", (GROUP_CHAT,))
            except Exception:
                pass
        db.commit()
    try:
        from src.domains.runtime.im.handler_async import _repo_bind_cache
        _repo_bind_cache.clear()
    except Exception:
        pass
    yield
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM chat_conversations WHERE id LIKE 'conv_task%' OR im_channel_id=?", (GROUP_CHAT,))
            c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id=?", (GROUP_CHAT,))
        except Exception:
            pass
        db.commit()


def _clean_all():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM chat_conversations WHERE im_channel_id=?", (GROUP_CHAT,))
            c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id=?", (GROUP_CHAT,))
        except Exception:
            pass
        db.commit()


def _seed_group_binding(repo_key=None):
    rk = repo_key or GROUP_BOUND
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id=?", (GROUP_CHAT,))
        c.execute(
            "INSERT INTO repo_im_group_binding (im_chat_id, repo_key, source, bind_by, im_app_id, im_provider) "
            "VALUES (?, ?, 'gitcode', '2', 'cli_test', 'feishu')",
            (GROUP_CHAT, rk))
        db.commit()


def _seed_conversation(conv_type="task", repo_key=TASK_REPO):
    cid = TASK_CONV_ID if conv_type == "task" else "conv_general_1"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM chat_conversations WHERE id IN (?, 'conv_general_1')", (cid,))
        c.execute(
            "INSERT INTO chat_conversations (id, user_id, repo_key, im_channel_id, conv_type, issue_number, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'active')",
            (cid, USER, repo_key or "", GROUP_CHAT, conv_type, 5 if repo_key else 0))
        db.commit()
        return cid


def _resolve_exec_repo():
    from src.domains.runtime.im.handler_async import _resolve_feishu_exec_repo
    return _resolve_feishu_exec_repo(GROUP_BOUND, GROUP_CHAT, USER)


class TestTaskSessionRepoAlignment:
    def test_ut01_task_session_aligns_repo(self):
        _seed_group_binding()
        _seed_conversation("task", TASK_REPO)
        got = _resolve_exec_repo()
        assert got == TASK_REPO, f"task 会话应覆盖群绑定, got {got}"

    def test_ut02_general_keeps_group_bound(self):
        _clean_all()
        _seed_group_binding()
        _seed_conversation("general", GROUP_BOUND)
        got = _resolve_exec_repo()
        assert got == GROUP_BOUND, f"general 会话不应覆盖, got {got}"

    def test_ut03_task_without_repo_keeps_group_bound(self):
        _seed_group_binding()
        _seed_conversation("task", "")
        got = _resolve_exec_repo()
        assert got == GROUP_BOUND, f"空 repo_key 不应覆盖, got {got}"

    def test_ut04_no_conversation_keeps_group_bound(self):
        _clean_all()
        _seed_group_binding()
        got = _resolve_exec_repo()
        assert got == GROUP_BOUND

    def test_ut05_task_conv_detector(self):
        from src.domains.runtime.im.handler_async import _resolve_task_conversation
        _seed_conversation("task", TASK_REPO)
        conv = _resolve_task_conversation(GROUP_CHAT, USER)
        assert conv is not None
        assert conv["conv_type"] == "task"
        assert conv["repo_key"] == TASK_REPO

    def test_ut05b_general_not_detected(self):
        from src.domains.runtime.im.handler_async import _resolve_task_conversation
        _clean_all()
        _seed_conversation("general", GROUP_BOUND)
        assert _resolve_task_conversation(GROUP_CHAT, USER) is None

    def test_ut05c_no_conv_not_detected(self):
        from src.domains.runtime.im.handler_async import _resolve_task_conversation
        _clean_all()
        assert _resolve_task_conversation(GROUP_CHAT, USER) is None


class TestRepoCardUnboundHint:

    @staticmethod
    def _render(card):
        if isinstance(card, dict):
            return card
        from src.domains.runtime.im.channel.renderers.feishu import FeishuCardRenderer
        return FeishuCardRenderer().render(card).payload

    """未绑定仓库时 `/repo` 卡片应带明确提示（feishu-task-session-repo-alignment-design.md 补充）。"""

    @staticmethod
    def _call(unbound_hint):
        from src.domains.runtime.im.handler_async import _send_repo_card, _repo_bind_cache
        from src.domains.runtime.im.feishu_async import BotContext
        _repo_bind_cache.clear()
        api = AsyncMock()
        ctx = BotContext(app_id="cli_test", app_secret="s", bot_type="chat_bot", name="test")
        got = []

        async def _fake_send_card(ctx_, api_, msg_id_, card):
            got.append(card)
            return True
        with patch("src.domains.mgmt.user.db.get_managed_repos", return_value=[
            {"repo_key": "gitcode:owner/a", "is_admin": 1, "is_join": 0},
            {"repo_key": "gitcode:owner/b", "is_admin": 0, "is_join": 1},
        ]), patch("src.domains.runtime.im.handler_async._current_bound_repo", return_value=""), \
             patch("src.domains.runtime.im.handler_async._send_card_reply", side_effect=_fake_send_card):
            asyncio.run(_send_repo_card(ctx, api, "oc_t", "msg1", 2, "cli_test", 1,
                                        unbound_hint=unbound_hint))
        return got[0]

    def test_ut09_unbound_hint_shown(self):
        card = self._render(self._call(unbound_hint=True))
        assert card["header"]["template"] == "red"
        assert "未绑定仓库" in card["header"]["title"]["content"]
        body = json.dumps(card["elements"], ensure_ascii=False)
        assert "未绑定仓库" in body
        assert "已托管仓库列表" in body
        assert "1. ⚠️" not in body, "提示行不应被编号"
        assert "1. owner/a（owner）" in body, "仓库编号应从 1 开始"
        assert "2. owner/b（member）" in body, "第二个仓库编号应为 2"

    def test_ut09b_explicit_repo_no_hint(self):
        card = self._render(self._call(unbound_hint=False))
        assert card["header"]["template"] == "blue"
        assert "未绑定仓库" not in card["header"]["title"]["content"]

    def test_ut09c_msg_calls_repo_card_with_hint(self):
        from src.domains.runtime.im.handler_async import process_chat_async, _repo_bind_cache
        from src.domains.runtime.im.feishu_async import BotContext
        _repo_bind_cache.clear()
        api = AsyncMock()
        got = []

        async def _fake_sc(ctx_, api_, msg_id_, card):
            got.append(card)
            return True
        with patch("src.domains.mgmt.user.db.get_managed_repos", return_value=[
            {"repo_key": "gitcode:owner/a", "is_admin": 1, "is_join": 0}]):
            with patch("src.domains.runtime.im.handler_async._send_card_reply", side_effect=_fake_sc):
                with patch("src.domains.runtime.im.handler_async.get_user_id_by_app_id", return_value=USER):
                    with patch("src.domains.runtime.im.handler_async._current_bound_repo", return_value=""):
                        ctx = BotContext(app_id="cli_test2", app_secret="s", bot_type="chat_bot", name="t")
                        parsed = {"type": "message", "text": "你好", "chat_id": "oc_x", "message_id": "msg_2",
                                  "sender_id": "u1", "sender_open_id": "ou_1", "chat_type": "group"}
                        asyncio.run(process_chat_async(ctx, api, parsed))
        assert got, "应发出 /repo 卡片"
        card = self._render(got[0])
        assert card["header"]["template"] == "red"
        assert "未绑定仓库" in card["header"]["title"]["content"]
