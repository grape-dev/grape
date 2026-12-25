import asyncio
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))


from tests.mgmt.test_feishu_navigation_commands import (
    _clean,
    _ctx,
    _make_api_mock,
    _run_msg,
    _seed,
)


def test_group_help_card_goes_to_group_chat():
    _seed()
    try:
        api = _run_msg("/help")
        kw = api.send_quick_cmd_card.await_args.kwargs
        assert kw.get("chat_id") == "nav_chat", f"群里必须回到群里: {kw}"
    finally:
        _clean()


def test_p2p_help_card_stays_dm():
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



def _card_parsed(chat_id="nav_chat"):
    return {"type": "message", "text": "/help", "chat_id": chat_id,
            "message_id": "msg_card", "sender_id": "sender_1",
            "sender_open_id": "ou_nav", "chat_type": "p2p",
            "_card_value": {"cmd": "/help"}, "_action_token": "tok_1"}


def test_group_card_callback_help_goes_to_group_chat():
    from unittest.mock import AsyncMock

    from src.domains.runtime.im.handler_async import process_chat_async

    _seed()
    try:
        api = _make_api_mock()
        api.chat_is_group = AsyncMock(return_value=True)
        asyncio.run(process_chat_async(_ctx(), api, _card_parsed()))
        assert api.chat_is_group.await_count == 1, "卡片回调必须回查会话类型"
        kw = api.send_quick_cmd_card.await_args.kwargs
        assert kw.get("chat_id") == "nav_chat", f"群里必须回到群里: {kw}"
    finally:
        _clean()


def test_p2p_card_callback_help_stays_dm():
    from unittest.mock import AsyncMock

    from src.domains.runtime.im.handler_async import process_chat_async

    _seed()
    try:
        api = _make_api_mock()
        api.chat_is_group = AsyncMock(return_value=False)
        asyncio.run(process_chat_async(_ctx(), api, _card_parsed()))
        kw = api.send_quick_cmd_card.await_args.kwargs
        assert kw.get("chat_id") == "", f"私聊不该指定 chat_id: {kw}"
    finally:
        _clean()


def test_chat_lookup_failure_falls_back_to_dm():
    from unittest.mock import AsyncMock

    from src.domains.runtime.im.handler_async import process_chat_async

    _seed()
    try:
        api = _make_api_mock()
        api.chat_is_group = AsyncMock(side_effect=RuntimeError("chat api down"))
        asyncio.run(process_chat_async(_ctx(), api, _card_parsed()))
        kw = api.send_quick_cmd_card.await_args.kwargs
        assert kw.get("chat_id") == "", f"回查失败应退回私聊: {kw}"
    finally:
        _clean()




class _Get:
    def __init__(self, payloads):
        self.payloads = payloads if isinstance(payloads, list) else [payloads]
        self.calls = 0
        self.url = ""

    def get(self, url, **kwargs):
        self.url = url
        payload = self.payloads[min(self.calls, len(self.payloads) - 1)]
        self.calls += 1
        if isinstance(payload, Exception):
            raise payload
        resp = _Resp(payload)

        class _Ctx:
            async def __aenter__(self):
                return resp

            async def __aexit__(self, *a):
                return False

        return _Ctx()


class _GetSession:
    def __init__(self, payloads):
        self.last = _Get(payloads)

    def get(self, url, **kwargs):
        return self.last.get(url, **kwargs)


def test_channel_chat_mode_group_is_group():
    from src.domains.runtime.im.feishu_async import BotContext

    session = _GetSession({"code": 0, "data": {"chat_mode": "group"}})
    api = _feishu_api(session)
    _seed()
    try:
        assert asyncio.run(api.is_group_chat(BotContext(app_id="a", app_secret="s"), "oc_grp")) is True
        assert "/im/v1/chats/oc_grp" in session.last.url
        assert asyncio.run(api.is_group_chat(BotContext(app_id="a", app_secret="s"), "oc_grp")) is True
        assert session.last.calls == 1, "同一会话必须走缓存"
    finally:
        _clean()


def test_channel_chat_mode_p2p_and_error_are_dm():
    from src.domains.runtime.im.feishu_async import BotContext

    ctx = BotContext(app_id="a", app_secret="s")
    api = _feishu_api(_GetSession({"code": 0, "data": {"chat_mode": "p2p"}}))
    _seed()
    try:
        assert asyncio.run(api.is_group_chat(ctx, "oc_dm")) is False
        api2 = _feishu_api(_GetSession({"code": 230002, "msg": "chat not found"}))
        assert asyncio.run(api2.is_group_chat(ctx, "oc_unknown")) is False
        api3 = _feishu_api(_GetSession(RuntimeError("network down")))
        assert asyncio.run(api3.is_group_chat(ctx, "oc_err")) is False
        assert asyncio.run(api3.is_group_chat(ctx, "")) is False
    finally:
        _clean()




def test_card_chat_type_resolved_to_group_by_fetcher():
    from src.domains.runtime.im.feishu_async import _resolve_card_chat_type

    class _Api:
        async def is_group_chat(self, _ctx, _chat):
            return True

    parsed = {"chat_type": "p2p", "chat_id": "oc_grp", "_action_token": "tok"}
    asyncio.run(_resolve_card_chat_type(object(), _Api(), parsed))
    assert parsed["chat_type"] == "group"


def test_card_chat_type_lookup_failure_keeps_p2p():
    from src.domains.runtime.im.feishu_async import _resolve_card_chat_type

    class _Api:
        async def is_group_chat(self, _ctx, _chat):
            raise RuntimeError("chat api down")

    parsed = {"chat_type": "p2p", "chat_id": "oc_x", "_action_token": "tok"}
    asyncio.run(_resolve_card_chat_type(object(), _Api(), parsed))
    assert parsed["chat_type"] == "p2p"

    called = []

    class _Api2:
        async def is_group_chat(self, _ctx, _chat):
            called.append(_chat)
            return True

    plain = {"chat_type": "p2p", "chat_id": "oc_x"}
    asyncio.run(_resolve_card_chat_type(object(), _Api2(), plain))
    assert plain["chat_type"] == "p2p" and called == []


def test_adapter_card_chat_type_resolution():
    from src.domains.runtime.im.adapters.feishu.wire import apply_card_chat_type

    async def _async_true(_chat):
        return True

    parsed = {"chat_type": "p2p", "chat_id": "oc_grp", "_action_token": "tok"}
    asyncio.run(apply_card_chat_type(parsed, _async_true))
    assert parsed["chat_type"] == "group"

    sync_parsed = {"chat_type": "p2p", "chat_id": "oc_grp", "_action_token": "tok"}
    asyncio.run(apply_card_chat_type(sync_parsed, lambda _c: True))
    assert sync_parsed["chat_type"] == "group"

    dm = {"chat_type": "p2p", "chat_id": "oc_x", "_action_token": "tok"}

    def _boom(_c):
        raise RuntimeError("boom")

    asyncio.run(apply_card_chat_type(dm, _boom))
    assert dm["chat_type"] == "p2p"
    asyncio.run(apply_card_chat_type(dm, None))
    assert dm["chat_type"] == "p2p"


def test_legacy_egress_exposes_chat_is_group():
    from src.domains.runtime.im.feishu_async import BotContext

    session = _GetSession({"code": 0, "data": {"chat_mode": "group"}})
    api = _feishu_api(session)
    _seed()
    try:
        assert hasattr(api, "chat_is_group"), "FeishuAsync 缺 chat_is_group，legacy 路径只能降级私聊"
        assert asyncio.run(api.chat_is_group(BotContext(app_id="a", app_secret="s"), "oc_grp")) is True
    finally:
        _clean()


def test_bind_reject_card_mentions_identity_when_unknown():
    from src.domains.runtime.im.handler_async import _bind_rejected_card

    card = _bind_rejected_card("gitcode:o/r", unknown_user=True)
    body = str(card)
    assert "关联" in body, body
    plain = str(_bind_rejected_card("gitcode:o/r"))
    assert "关联" not in plain, plain


def test_card_callback_counts_as_addressed_in_group():
    from src.domains.runtime.im.adapters.feishu.inbound import parsed_to_inbound

    card = {"text": "/help", "chat_id": "oc_grp", "chat_type": "group",
            "sender_open_id": "ou_nav", "message_id": "evt_card",
            "_reply_id": "om_card", "_card_value": {"cmd": "/help"},
            "_action_token": "tok", "mentioned_bot": False, "msg_type": "text"}
    msg = parsed_to_inbound(card)
    assert msg.addressed_to_bot is True, "卡片回调是直接交互，不该按闲聊过滤"

    chat = {"text": "闲聊", "chat_id": "oc_grp", "chat_type": "group",
            "sender_open_id": "ou_x", "message_id": "evt_chat",
            "mentioned_bot": False, "msg_type": "text"}
    assert parsed_to_inbound(chat).addressed_to_bot is False




def test_accepts_kwarg_probe_three_shapes():
    from src.domains.runtime.im.engine_wiring import _accepts_kwarg

    async def with_kw(_ctx, _eg, text, chat_type=""):
        return text

    async def without_kw(_ctx, _eg, text):
        return text

    async def var_kw(_ctx, _eg, text, **kw):
        return text

    assert _accepts_kwarg(with_kw, "chat_type") is True
    assert _accepts_kwarg(without_kw, "chat_type") is False
    assert _accepts_kwarg(var_kw, "chat_type") is True
    assert _accepts_kwarg(dict.update, "chat_type") is False


def test_feishu_wiring_injects_chat_kind_fetcher():
    import inspect

    from src.domains.runtime.im import engine_wiring as ew_mod
    from src.domains.runtime.im.adapters.feishu import channel as chan_mod

    wiring_src = inspect.getsource(ew_mod)
    assert "chat_kind_fetcher=_chat_kind" in wiring_src, "装配层丢了 chat_kind_fetcher 注入"
    assert "is_group_chat(pair[0], chat_id)" in wiring_src, "回查没有走 FeishuAsync"

    chan_src = inspect.getsource(chan_mod)
    assert "apply_card_chat_type(parsed, self._chat_kind_fetcher)" in chan_src, \
        "渠道分发前没调用 apply_card_chat_type"
