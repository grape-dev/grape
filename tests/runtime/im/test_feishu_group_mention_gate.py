"""Feishu group @-gate, late-event guard and connection observability.

Background: the group "addressed to me" decision used to be inferred from
"nothing left after stripping every @", which is true for plain small talk,
for @someone-else and for @all alike. All of them were treated as addressed,
so a group broadcast could trigger a reply (or an account-binding card).
The decision is now derived from the *mentions* array against the bot's own
open_id, group broadcasts older than the late-drop window are discarded, and
each accepted inbound logs its Feishu-to-process lag.

No production identifiers appear here: all ids are placeholders.
"""
import asyncio
import json
import time

import pytest

# 可选平台 SDK（仅 pyproject im extra / requirements-local.txt），缺席只跳过本模块，
# 不得让整轮收集以 ImportError rc=2 中断（Issue #7578）。
pytest.importorskip("lark_oapi", reason="lark_oapi SDK 未安装：飞书用例跳过")
from lark_oapi.ws.enum import FrameType, MessageType
from lark_oapi.ws.pb.pbbp2_pb2 import Frame

from src.domains.runtime.im.adapters.feishu.channel import (
    LATE_DROP_SECS, FeishuChannel, _inbound_lag_secs,
)
from src.domains.runtime.im.adapters.feishu.inbound import parsed_to_inbound
from src.domains.runtime.im.adapters.feishu.wire import _parse_event
from src.domains.runtime.im.channel.channel import CancelContext, ChannelConfig
from src.domains.runtime.im.channel.types import Type

BOT_OPEN_ID = "ou_bot_self"


def _event(text, mentions=None, chat_type="group", create_time=None):
    message = {
        "chat_id": "oc_placeholder",
        "chat_type": chat_type,
        "message_id": "om_%d" % (time.time_ns() % 10 ** 12),
        "message_type": "text",
        "content": json.dumps({"text": text}),
        "create_time": str(create_time if create_time is not None else int(time.time() * 1000)),
    }
    if mentions is not None:
        message["mentions"] = mentions
    return {
        "header": {"event_type": "im.message.receive_v1", "event_id": "evt_placeholder"},
        "event": {
            "message": message,
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_sender", "user_id": "u_sender"}},
        },
    }


def _mention_bot():
    return [{"key": "@_user_1", "id": {"open_id": BOT_OPEN_ID}, "name": "Bot"}]


def _mention_all():
    return [{"key": "@_all", "id": {}, "name": "all"}]


class _Bare(FeishuChannel):
    """Channel instance without the real connect machinery (unit-level gate tests)."""

    def __init__(self, bot_open_id=BOT_OPEN_ID):
        self._bot_open_id = bot_open_id
        self._bot_user_id = ""
        self._bot_identity_resolved = bool(bot_open_id)


# --- wire: mentions must survive parsing -----------------------------------

def test_parse_keeps_mention_ids_and_create_time():
    parsed = _parse_event(_event("@_user_1 帮我看下", _mention_bot()))
    assert parsed["mentions"][0]["open_id"] == BOT_OPEN_ID
    assert parsed["mentioned_all"] is False
    assert parsed["create_time"].isdigit()


def test_parse_marks_mention_all():
    parsed = _parse_event(_event("@_all 今天看版本质量", _mention_all()))
    assert parsed["mentioned_all"] is True
    assert parsed["mentions"][0]["is_all"] is True


# --- inbound: group addressing relies on mentioned_bot ---------------------

def test_group_broadcast_not_addressed():
    parsed = _parse_event(_event("@_all 今天看版本质量", _mention_all()))
    parsed["mentioned_bot"] = False
    assert parsed_to_inbound(parsed).addressed_to_bot is False


def test_group_bot_mention_addressed():
    parsed = _parse_event(_event("@_user_1 帮我看下", _mention_bot()))
    parsed["mentioned_bot"] = True
    assert parsed_to_inbound(parsed).addressed_to_bot is True


def test_group_bare_mention_without_body_addressed():
    parsed = _parse_event(_event("@_user_1", _mention_bot()))
    assert parsed["text"] == ""
    parsed["mentioned_bot"] = True
    assert parsed_to_inbound(parsed).addressed_to_bot is True


def test_direct_message_always_addressed():
    parsed = _parse_event(_event("hello", chat_type="p2p"))
    parsed["mentioned_bot"] = False
    assert parsed_to_inbound(parsed).addressed_to_bot is True


# --- channel gate ----------------------------------------------------------

def test_mention_all_is_not_a_mention_by_default():
    ch = _Bare()
    assert ch._mention_hit(_parse_event(_event("@_all hi", _mention_all()))) is False


def test_mention_of_another_user_is_not_a_mention():
    ch = _Bare()
    other = [{"key": "@_user_1", "id": {"open_id": "ou_someone_else"}, "name": "Someone"}]
    assert ch._mention_hit(_parse_event(_event("@_user_1 hi", other))) is False


def test_bot_mention_hits():
    ch = _Bare()
    assert ch._mention_hit(_parse_event(_event("@_user_1 hi", _mention_bot()))) is True


def test_unresolved_identity_falls_back_to_legacy_behaviour():
    """If bot/v3/info failed, don't swallow an entire group's messages."""
    ch = _Bare(bot_open_id="")
    assert ch._mention_hit(_parse_event(_event("plain text"))) is True


def test_late_group_broadcast_is_dropped():
    ch = _Bare()
    now = int(time.time() * 1000)
    parsed = _parse_event(_event("@_all old notice", _mention_all(), create_time=now - 65 * 60000))
    lag = _inbound_lag_secs(parsed["create_time"])
    assert lag > LATE_DROP_SECS
    assert ch._should_drop_late(parsed, True, lag) is True


def test_late_command_and_late_direct_message_survive():
    ch = _Bare()
    now = int(time.time() * 1000)
    parsed = _parse_event(_event("@_user_1 /status", _mention_bot(), create_time=now - 65 * 60000))
    lag = _inbound_lag_secs(parsed["create_time"])
    assert ch._should_drop_late(parsed, True, lag) is False
    fresh = _parse_event(_event("@_user_1 hi", _mention_bot(), chat_type="p2p"))
    assert ch._should_drop_late(fresh, False, 10_000) is False


# --- channel end to end (real frame -> connect -> handler) ----------------

def _frame(text, mentions=None, chat_type="group", create_time=None):
    frame = Frame()
    frame.method = FrameType.DATA.value
    frame.SeqID = 0
    frame.LogID = 0
    frame.service = 1
    frame.headers.add(key="type", value=MessageType.EVENT.value)
    frame.headers.add(key="message_id", value="frame_placeholder")
    frame.payload = json.dumps(_event(text, mentions, chat_type, create_time)).encode()
    return frame.SerializeToString()


class _FakeWs:
    def __init__(self, frames):
        self._frames = list(frames)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, data):
        return None

    async def close(self):
        return None


def _drive(frames):
    handled = []

    async def handler(ctx, msg):
        handled.append(msg)

    async def main():
        cfg = ChannelConfig(type=Type.FEISHU, raw={"app_id": "cli_placeholder", "app_secret": "x"},
                            inbound_handler=handler)
        ch = FeishuChannel(
            cfg, sender=object(),
            ws_connect=lambda url, **kw: _FakeWs(frames),
            seen_loader=lambda app_id: set(),   # don't touch the real dedup store
            seen_persist=lambda *a, **k: None,
            seen_cleanup=lambda *a, **k: None,
            bot_info_fetcher=lambda a, s: asyncio.sleep(0, result=(BOT_OPEN_ID, "")),
        )
        ch._endpoint = lambda a, s: asyncio.sleep(0, result=("wss://placeholder?fpid=1", 0))
        ch._lease_checker = None
        try:
            await ch.connect(CancelContext())
        except Exception:  # noqa: BLE001 - fake ws ends the loop with an error/close
            pass
        await asyncio.sleep(0.05)

    asyncio.run(main())
    return handled


def test_group_broadcast_never_reaches_handler_as_addressed():
    handled = _drive([_frame("@_all 今天看版本质量", _mention_all())])
    assert len(handled) == 1
    assert handled[0].addressed_to_bot is False


def test_group_bot_mention_reaches_handler_as_addressed():
    handled = _drive([_frame("@_user_1 帮我看下", _mention_bot())])
    assert len(handled) == 1
    assert handled[0].addressed_to_bot is True


def test_late_group_mention_never_reaches_handler():
    old = int(time.time() * 1000) - 65 * 60000
    assert _drive([_frame("@_user_1 帮我看下", _mention_bot(), create_time=old)]) == []


def test_direct_message_reaches_handler():
    handled = _drive([_frame("hello", chat_type="p2p")])
    assert len(handled) == 1
    assert handled[0].addressed_to_bot is True