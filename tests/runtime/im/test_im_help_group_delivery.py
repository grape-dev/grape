"""帮助按钮/命令的投递位置：群里点「帮助」必须在群里看到回执，不能只发私聊。

旧实现：/help → egress.send_quick_cmd_card(ctx, sender_open_id)，飞书消息一律
receive_id_type=open_id 发私聊；群里那张卡毫无变化，用户观感「按钮点了没反应」。
"""
import asyncio
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest  # noqa: E402

from tests.mgmt.test_feishu_navigation_commands import (  # noqa: E402
    _clean, _ctx, _make_api_mock, _run_msg, _seed,
)


def test_group_help_card_goes_to_group_chat():
    """群聊 /help：帮助卡发到本群（chat_id），不是点击人私聊。"""
    _seed()
    try:
        api = _run_msg("/help")
        kw = api.send_quick_cmd_card.await_args.kwargs
        assert kw.get("chat_id") == "nav_chat", f"群里必须回到群里: {kw}"
    finally:
        _clean()


def test_p2p_help_card_stays_dm():
    """私聊 /help：维持旧行为，发到用户私聊（chat_id 为空）。"""
    from src.domains.runtime.im.handler_async import process_chat_async

    _seed()
    try:
        api = _make_api_mock()
        parsed = {"type": "message", "text": "/help", "chat_id": "nav_chat",
                  "message_id": "msg_p2p", "sender_id": "sender_1",
                  "sender_open_id": "ou_nav", "chat_type": "p2p"}
        asyncio.run(process_chat_async(_ctx(), api, parsed))
        kw = api.send_quick_cmd_card.await_args.kwargs
        assert kw.get("chat_id") == "", f"私聊不该指定 chat_id: {kw}"
    finally:
        _clean()


# ---- 飞书发送层：receive_id_type 必须跟着 chat_id 走 ----


class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.status = 200

    async def json(self):
        return self._payload


class _Post:
    def __init__(self, payload):
        self.payload = payload
        self.url = ""
        self.kwargs = {}

    def post(self, url, **kwargs):
        self.url = url
        self.kwargs = kwargs
        resp = _Resp(self.payload)

        class _Ctx:
            async def __aenter__(self):
                return resp

            async def __aexit__(self, *a):
                return False

        return _Ctx()


class _Session:
    def __init__(self, payload):
        self.last = _Post(payload)

    def post(self, url, **kwargs):
        return self.last.post(url, **kwargs)


def _feishu_api(session):
    from src.domains.runtime.im.feishu_async import FeishuAsync

    api = FeishuAsync()

    async def _token(_ctx):
        return "t-test"

    async def _sess():
        return session

    api._ensure_token = _token
    api._get_session = _sess
    return api


def test_feishu_quick_cmd_card_uses_chat_id_when_given():
    from src.domains.runtime.im.feishu_async import BotContext

    session = _Session({"code": 0, "data": {"message_id": "om_help_grp"}})
    api = _feishu_api(session)
    asyncio.run(api.send_quick_cmd_card(BotContext(app_id="a", app_secret="s"),
                                        "ou_clicker", chat_id="oc_group_1"))
    payload = session.last.kwargs["json"]
    assert "receive_id_type=chat_id" in session.last.url
    assert payload["receive_id"] == "oc_group_1"
    assert payload["msg_type"] == "interactive"


def test_feishu_quick_cmd_card_defaults_to_open_id():
    from src.domains.runtime.im.feishu_async import BotContext

    session = _Session({"code": 0, "data": {"message_id": "om_help_dm"}})
    api = _feishu_api(session)
    asyncio.run(api.send_quick_cmd_card(BotContext(app_id="a", app_secret="s"), "ou_clicker"))
    payload = session.last.kwargs["json"]
    assert "receive_id_type=open_id" in session.last.url
    assert payload["receive_id"] == "ou_clicker"