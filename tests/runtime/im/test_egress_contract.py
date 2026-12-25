import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.domains.runtime.im.channel.capability import Capability
from src.domains.runtime.im.channel.message import OutboundMessage, SendResult
from src.domains.runtime.im.engine.egress import (
    HandlerEgress, egress_mode, _always_valid, _is_feishu_id_valid,
)
from src.domains.runtime.im.engine.metrics import EngineMetrics
from src.domains.runtime.im.engine.replier import Replier


class FakeSender:

    def __init__(self, caps=Capability.TEXT, calls=None):
        self._caps = caps
        self.calls = calls if calls is not None else []

    def capabilities(self):
        return self._caps

    async def send(self, out: OutboundMessage) -> SendResult:
        self.calls.append(out)
        return SendResult(ok=True, message_id="mid_out_1")


class Metrics:
    def __init__(self):
        self.failed = 0
        self.degraded = 0

    def record_failed(self):
        self.failed += 1

    def record_degraded(self):
        self.degraded += 1


def _ctx():
    return SimpleNamespace(app_id="app_1", name="t")



def test_text_only_channel_strips_markdown_and_counts_degraded():
    m = Metrics()
    sender = FakeSender(Capability.TEXT)
    eg = HandlerEgress(AsyncMock(), Replier(sender), metrics=m,
                       mode="replier", msg_id_validator=_always_valid)
    mid = asyncio.run(eg.reply_card(_ctx(), "m1", "**标题** `code`", chat_id="cid1"))
    assert mid == "mid_out_1"
    out = sender.calls[0]
    assert "**" not in out.text and "`" not in out.text
    assert out.chat_id == "cid1"
    assert out.metadata.get("degraded") == "text_fallback"


def test_message_edit_missing_degrades_to_append():
    m = Metrics()
    sender = FakeSender(Capability.TEXT | Capability.RICH_CARD)
    eg = HandlerEgress(AsyncMock(), Replier(sender), metrics=m,
                       mode="replier", msg_id_validator=_always_valid)
    ok = asyncio.run(eg.update_message(_ctx(), "m1", "流式增量", chat_id="cid1"))
    assert ok is True
    out = sender.calls[0]
    assert out.text == "流式增量"
    assert m.degraded == 1


def test_reaction_unsupported_is_explicit_noop():
    m = Metrics()
    api = AsyncMock()
    sender = FakeSender(Capability.TEXT)
    eg = HandlerEgress(api, Replier(sender), metrics=m,
                       mode="replier", msg_id_validator=_always_valid)
    asyncio.run(eg.add_reaction(_ctx(), "m1", "OK"))
    api.add_reaction.assert_not_awaited()
    assert m.degraded == 1



def test_empty_route_records_failed_not_silent():
    m = Metrics()
    sender = FakeSender(Capability.TEXT)
    eg = HandlerEgress(AsyncMock(), Replier(sender), metrics=m,
                       mode="replier", default_route="", msg_id_validator=_always_valid)
    mid = asyncio.run(eg.reply_text(_ctx(), "", "hello"))
    assert mid == ""
    assert sender.calls == []
    assert m.failed == 1


def test_dingtalk_webhook_missing_route_raises_for_counting():
    from src.domains.runtime.im.adapters.dingtalk.outbound import (
        WebhookRegistry, send_markdown_via_webhook, send_text_via_webhook,
    )

    reg = WebhookRegistry()
    assert reg.lookup("cid_unknown") == ""
    with pytest.raises(LookupError):
        asyncio.run(send_text_via_webhook("cid_unknown", "hi", registry=reg))
    with pytest.raises(LookupError):
        asyncio.run(send_markdown_via_webhook("cid_unknown", "# hi", registry=reg))



def test_dual_channel_replay_same_egress_contract():
    feishu_calls, dingtalk_calls = [], []
    feishu = FakeSender(Capability.TEXT | Capability.RICH_CARD | Capability.REACTION
                        | Capability.MESSAGE_EDIT, feishu_calls)
    dingtalk = FakeSender(Capability.TEXT | Capability.RICH_CARD, dingtalk_calls)

    for sender, validator in ((feishu, _is_feishu_id_valid),
                              (dingtalk, _always_valid)):
        eg = HandlerEgress(AsyncMock(), Replier(sender), mode="replier",
                           msg_id_validator=validator, default_route="cid_9")
        asyncio.run(eg.reply_text(_ctx(), "mid_9", "你好"))
        asyncio.run(eg.reply_card(_ctx(), "mid_9", "# 标题\n- 列表"))

    assert [c.chat_id for c in feishu_calls] == ["cid_9", "cid_9"]
    assert [c.chat_id for c in dingtalk_calls] == ["cid_9", "cid_9"]
    assert feishu_calls[1].text == dingtalk_calls[1].text == "# 标题\n- 列表"


def test_dingtalk_msgid_shape_never_blocks_delivery():
    sender = FakeSender(Capability.TEXT)
    eg = HandlerEgress(AsyncMock(), Replier(sender), mode="replier",
                       msg_id_validator=_always_valid)
    assert eg.message_id_valid("dingtalk-msg-abc") is True
    assert eg.message_id_valid("") is False
    feishu_eg = HandlerEgress(AsyncMock(), Replier(sender), mode="replier",
                              msg_id_validator=_is_feishu_id_valid)
    assert feishu_eg.message_id_valid("dingtalk-msg-abc") is False
    assert feishu_eg.message_id_valid("om_x") is True



def test_legacy_mode_passes_through_verbatim():
    api = AsyncMock()
    api.reply_text.return_value = "om_r"
    api.reply_card.return_value = "om_c"
    eg = HandlerEgress(api, None, mode="legacy")
    assert eg.mode == "legacy"
    out = asyncio.run(eg.reply_text(_ctx(), "om_1", "text"))
    api.reply_text.assert_awaited_once_with(_ctx(), "om_1", "text")
    assert out == "om_r"
    asyncio.run(eg.reply_card(_ctx(), "om_2", "card", title="T", template="green"))
    api.reply_card.assert_awaited_once_with(_ctx(), "om_2", "card", title="T", template="green")
    asyncio.run(eg.update_card_by_token(_ctx(), "tok", {"card": 1}))
    api.update_card_by_token.assert_awaited_once_with(_ctx(), "tok", {"card": 1})
    asyncio.run(eg.add_reaction(_ctx(), "om_3", "OK"))
    api.add_reaction.assert_awaited_once_with(_ctx(), "om_3", "OK")


def test_legacy_mode_uses_om_prefix_probe():
    eg = HandlerEgress(AsyncMock(), None, mode="legacy")
    assert eg.message_id_valid("om_x") is True
    assert eg.message_id_valid("msg_1") is False



def test_egress_mode_default_replier_and_env_override(monkeypatch, tmp_path):
    monkeypatch.delenv("GRAPE_IM_EGRESS_MODE", raising=False)
    monkeypatch.setenv("GRAPE_IM_EGRESS_MODE_FILE", str(tmp_path / "no_such_file"))
    assert egress_mode() == "replier"
    monkeypatch.setenv("GRAPE_IM_EGRESS_MODE", "legacy")
    assert egress_mode() == "legacy"
    monkeypatch.setenv("GRAPE_IM_EGRESS_MODE", "replier")
    assert egress_mode() == "replier"


def test_egress_mode_file_overrides_env(monkeypatch, tmp_path):
    mode_file = tmp_path / "im_egress_mode"
    monkeypatch.setenv("GRAPE_IM_EGRESS_MODE", "replier")
    monkeypatch.setenv("GRAPE_IM_EGRESS_MODE_FILE", str(mode_file))
    mode_file.write_text("legacy")
    assert egress_mode() == "legacy"
    mode_file.write_text("replier")
    assert egress_mode() == "replier"
    mode_file.write_text("garbage")
    assert egress_mode() == "replier"



def test_default_route_used_when_call_site_omits_chat_id():
    sender = FakeSender(Capability.TEXT)
    eg = HandlerEgress(AsyncMock(), Replier(sender), mode="replier",
                       msg_id_validator=_always_valid, default_route="cid_ding")
    asyncio.run(eg.reply_text(_ctx(), "mid_1", "hi"))
    assert sender.calls[0].chat_id == "cid_ding"


def test_metrics_engine_degraded_key_exposed():
    m = EngineMetrics()
    m.record_degraded()
    snap = m.snapshot()
    assert snap["total_messages_degraded"] == 1


def test_raw_card_flattens_to_text_on_card_less_channel():
    m = Metrics()
    sender = FakeSender(Capability.TEXT)
    eg = HandlerEgress(AsyncMock(), Replier(sender), metrics=m,
                       mode="replier", msg_id_validator=_always_valid)
    card = {"header": {"title": {"tag": "plain_text", "content": "📁 选择仓库"}},
            "elements": [{"tag": "div", "text": {"tag": "lark_md",
                                                 "content": "1. example-org/hello-blog-2"}}]}
    ok = asyncio.run(eg.send_raw_card(_ctx(), "m1", card, chat_id="cid1"))
    assert ok is True
    out = sender.calls[0]
    assert out.text.strip(), "卡片压平后不得为空"
    assert "example-org/hello-blog-2" in out.text
    assert m.degraded == 1
