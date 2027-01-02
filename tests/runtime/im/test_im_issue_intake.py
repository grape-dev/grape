from __future__ import annotations

import asyncio
import os

import pytest
from unittest.mock import AsyncMock, patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.im.feishu_async import BotContext
from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _clear_repo_bind_cache():
    from src.domains.runtime.im.handler_async import _repo_bind_cache
    _repo_bind_cache.clear()
    yield
    _repo_bind_cache.clear()


def _ctx():
    return BotContext(app_id="cli_ims", app_secret="s", bot_type="chat_bot", name="chat-ims")


def _seed(identity_only: bool = False, channel_type: str = "wecom"):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key) VALUES ('ims-sess', 1, '')")
        if not identity_only:
            c.execute(
                "INSERT OR REPLACE INTO repo_im_group_binding (im_chat_id, repo_key, source, bind_by, im_app_id) "
                "VALUES ('ims_chat', 'gitcode:imsuser/imsr1', 'gitcode', 'sender_1', 'cli_ims')")
        else:
            c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id='ims_chat'")
        db.commit()
    from src.domains.runtime.im.engine_wiring import sync_installation
    sync_installation("user", owner_user_id="1", app_id="cli_ims",
                      app_secret="sec", channel_type=channel_type)


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id='ims_chat'")
        c.execute("DELETE FROM chat_agent_session WHERE id='ims-sess'")
        c.execute("DELETE FROM grape_t_channel_installation WHERE legacy_app_id='cli_ims'")
        db.commit()


def _run(egress, text, app_id="cli_ims"):
    from src.domains.runtime.im.handler_async import process_command_async
    return asyncio.run(process_command_async(
        BotContext(app_id=app_id, app_secret="s", bot_type="chat_bot", name="chat-ims"),
        egress, text, "ims_chat", "sender_1", db,
        account=app_id, msg_id="msg_1", sender_open_id="ou_ims"))


def _sent_card(egress):
    assert egress.send_raw_card.called
    return egress.send_raw_card.call_args[0][2]


class TestIssueIntakeGates:

    def setup_method(self):
        _clean()

    def teardown_method(self):
        _clean()

    def test_unbound_user_gets_hint(self):
        egress = AsyncMock()
        out = _run(egress, "/issue 标题｜描述", app_id="cli_ims_unknown")
        assert out.startswith("❌")
        assert not egress.send_raw_card.called

    def test_no_repo_binding_sends_no_repo_card(self):
        _seed(identity_only=True)
        egress = AsyncMock()
        out = _run(egress, "/issue 标题｜描述")
        assert out == ""
        assert "未绑定仓库" in _sent_card(egress).title

    def test_missing_description_sends_usage_card(self):
        _seed()
        egress = AsyncMock()
        out = _run(egress, "/issue 只有标题没有描述")
        assert out == ""
        card = _sent_card(egress)
        assert "用法" in card.title

    def test_help_lists_issue_command(self):
        from src.domains.runtime.im.handler_async import _HELP_CARD
        assert "/issue" in _HELP_CARD


class TestIssueIntakeCreate:

    def setup_method(self):
        _clean()

    def teardown_method(self):
        _clean()

    def _patch_account(self, monkeypatch):
        from src.domains.mgmt.auth import grape_account_db as G
        monkeypatch.setattr(G, "get_grape_account_by_id",
                            lambda uid: {"username": "tester"})

    def test_pipe_separated_create_with_wecom_identity(self, monkeypatch):
        import src.domains.runtime.issues_center as IC
        self._patch_account(monkeypatch)
        _seed(channel_type="wecom")
        captured = {}

        async def _fake_create(body, user):
            captured["body"] = body
            captured["user"] = user
            return {"ok": True, "issue_number": 7, "message": "任务已创建，Issue 已同步"}

        monkeypatch.setattr(IC, "create_task_via_issue", _fake_create)
        egress = AsyncMock()
        out = _run(egress, "提需求 登录页偶发500｜点击登录后约一成概率返回500")
        assert out == ""
        assert captured["body"].repo_key == "gitcode:imsuser/imsr1"
        assert captured["body"].title == "登录页偶发500"
        assert captured["body"].description == "点击登录后约一成概率返回500"
        assert str(captured["user"]["id"]) == "1"
        assert captured["user"]["username"] == "tester"
        card = _sent_card(egress)
        body_text = card.blocks[0].text
        assert "Issue #7" in body_text
        assert "imsuser/imsr1" in body_text

    def test_multiline_description(self, monkeypatch):
        import src.domains.runtime.issues_center as IC
        self._patch_account(monkeypatch)
        _seed()
        captured = {}

        async def _fake_create(body, user):
            captured["body"] = body
            return {"ok": True, "issue_number": 8, "message": ""}

        monkeypatch.setattr(IC, "create_task_via_issue", _fake_create)
        egress = AsyncMock()
        out = _run(egress, "/issue 报表导出超时\n大数据量下导出 CSV 超过 60s 被网关断开")
        assert out == ""
        assert captured["body"].title == "报表导出超时"
        assert captured["body"].description == "大数据量下导出 CSV 超过 60s 被网关断开"

    def test_missing_git_token_maps_to_guidance(self, monkeypatch):
        import src.domains.runtime.issues_center as IC
        from fastapi import HTTPException
        self._patch_account(monkeypatch)
        _seed()

        async def _fake_create(body, user):
            raise HTTPException(status_code=424, detail={
                "code": 424, "error_code": "TASK_GIT_TOKEN_NOT_CONFIGURED",
                "message": "当前用户未配置可用的 Git token；请先在设置中配置后再建单"})

        monkeypatch.setattr(IC, "create_task_via_issue", _fake_create)
        egress = AsyncMock()
        out = _run(egress, "/issue 标题｜描述")
        assert "Git token" in out
        assert not egress.send_raw_card.called

    def test_account_missing_gets_hint(self, monkeypatch):
        import src.domains.runtime.issues_center as IC
        from src.domains.mgmt.auth import grape_account_db as G
        monkeypatch.setattr(G, "get_grape_account_by_id", lambda uid: None)
        _seed()
        egress = AsyncMock()
        out = _run(egress, "/issue 标题｜描述")
        assert out.startswith("❌")
