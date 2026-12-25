import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.im.adapters.dingtalk import cards as cards_mod
from src.domains.runtime.im.adapters.dingtalk.channel import _subscriptions
from src.domains.runtime.im.adapters.dingtalk.inbound import (
    CARD_CALLBACK_TOPIC,
    card_callback_to_inbound,
    event_to_inbound,
)
from src.domains.runtime.im.adapters.dingtalk.outbound import DingtalkSender
from src.domains.runtime.im.channel.capability import Capability

def _repo_root():
    from pathlib import Path
    p = Path(__file__).resolve()
    for parent in p.parents:
        if (parent / "src").is_dir():
            return parent
    return p.parents[-1]


def _frame(params: dict, *, chat_in_content: bool = False, typ: str = "actionCallback"):
    content = {
        "type": typ,
        "outTrackId": "grape-inst-abc123",
        "userId": "staff_1",
        "cardPrivateData": {"actionIds": ["btn_2"], "params": params},
    }
    data = {
        "type": "actionCallback",
        "outTrackId": "grape-inst-abc123",
        "userId": "staff_1",
        "content": json.dumps(content),
    }
    if chat_in_content:
        content["conversationId"] = "cid_from_content"
        data["content"] = json.dumps(content)
    return {"headers": {"topic": CARD_CALLBACK_TOPIC, "messageId": "m1"},
            "data": json.dumps(data)}


def test_card_callback_becomes_bind_command():
    msg = card_callback_to_inbound(_frame(
        {"action": "select", "cmd": "bind", "num": 2, "chat": "cidYkV5"}))
    assert msg is not None
    assert msg.command_text == "/bind 2"
    assert msg.source.chat_id == "cidYkV5"
    assert msg.source.sender_id == "staff_1"
    assert msg.addressed_to_bot is True
    assert msg.message_id.startswith("card:grape-inst-abc123:btn_2:/bind 2")


def test_card_callback_cancel():
    msg = card_callback_to_inbound(_frame({"action": "cancel", "chat": "cidYkV5"}))
    assert msg is not None and msg.command_text == "/cancel"


def test_card_callback_page():
    msg = card_callback_to_inbound(_frame(
        {"action": "page", "cmd": "repo", "page": 2, "chat": "cidYkV5"}))
    assert msg is not None and msg.command_text == "/repo 2"


def test_card_callback_without_chat_is_ignored():
    assert card_callback_to_inbound(_frame({"action": "select", "cmd": "bind", "num": 1})) is None
    assert card_callback_to_inbound(_frame(
        {"action": "select", "cmd": "bind", "num": 1}, chat_in_content=True)) is None


def test_card_callback_other_frames_untouched():
    assert card_callback_to_inbound({"headers": {"topic": "/v1.0/im/bot/messages/get"}}) is None
    assert card_callback_to_inbound(_frame({"action": "nope", "chat": "cid"})) is None
    assert card_callback_to_inbound(_frame({"action": "select", "cmd": "bind", "num": 1},
                                           typ="otherCallback")) is None


def test_card_frame_not_parsed_as_chat_message():
    assert event_to_inbound(_frame({"action": "select", "cmd": "bind", "num": 1,
                                    "chat": "cidYkV5"})) is None


def test_subscriptions_include_card_callback_only_when_enabled(monkeypatch):
    from src.domains.runtime.im.adapters.dingtalk import channel as ch
    monkeypatch.setattr(ch, "_card_switch_on", lambda: False)
    topics = [s.get("topic") for s in ch._subscriptions()]
    assert CARD_CALLBACK_TOPIC not in topics
    assert "/v1.0/im/bot/messages/get" in topics

    monkeypatch.setattr(ch, "_card_switch_on", lambda: True)
    topics = [s.get("topic") for s in ch._subscriptions()]
    assert CARD_CALLBACK_TOPIC in topics
    assert "/v1.0/im/bot/messages/get" in topics


def test_capability_card_action_only_in_interactive_mode():
    base = DingtalkSender(lambda *a, **k: "m", lambda *a, **k: "m",
                          lambda *a, **k: "m")
    assert not (base.capabilities() & Capability.CARD_ACTION)

    inter = DingtalkSender(lambda *a, **k: "m", lambda *a, **k: "m",
                           lambda *a, **k: "m", card_mode="interactive")
    caps = inter.capabilities()
    assert caps & Capability.CARD_ACTION
    assert caps & Capability.RICH_CARD
    assert caps & Capability.TEXT


class _FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self.content = b"{}"
        self._body = body or {}

    def json(self):
        return self._body


class _FakeClient:
    calls: list = []

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, method, url, json=None, headers=None):
        _FakeClient.calls.append({"method": method, "url": url, "json": json,
                                  "headers": headers})
        return _FakeResp()


@pytest.fixture
def fake_http(monkeypatch):
    _FakeClient.calls = []
    monkeypatch.setattr(cards_mod.httpx, "AsyncClient", _FakeClient)

    async def _token():
        return "tok_123"

    return lambda: cards_mod.DingtalkCardClient("app", "sec", token_provider=_token)


def test_create_and_deliver_payload_robot(fake_http):
    import asyncio
    client = fake_http()
    ok, _ = asyncio.run(client.create_and_deliver(
        "tpl_select", "track_1", {"title": "选择仓库", "body_md": "a\nb", "num": 3},
        conversation_id="cidYkV5", conversation_type="1", staff_id="staff_1"))
    assert ok
    call = _FakeClient.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/v1.0/card/instances/createAndDeliver")
    assert call["headers"]["x-acs-dingtalk-access-token"] == "tok_123"
    body = call["json"]
    assert body["cardTemplateId"] == "tpl_select"
    assert body["outTrackId"] == "track_1"
    assert body["callbackType"] == "STREAM"
    assert body["cardData"]["cardParamMap"] == {"title": "选择仓库", "body_md": "a\nb",
                                               "num": "3"}
    assert body["openSpaceId"] == "dtv1.card//IM_ROBOT.staff_1"
    assert body["imRobotOpenDeliverModel"] == {"spaceType": "IM_ROBOT"}


def test_create_and_deliver_payload_group(fake_http):
    import asyncio
    client = fake_http()
    ok, _ = asyncio.run(client.create_and_deliver(
        "tpl", "track_2", {"title": "t"},
        conversation_id="cidGROUP", conversation_type="2", robot_code="ding_app"))
    assert ok
    body = _FakeClient.calls[0]["json"]
    assert body["openSpaceId"] == "dtv1.card//IM_GROUP.cidGROUP"
    assert body["imGroupOpenDeliverModel"] == {"robotCode": "ding_app"}


def test_update_payload(fake_http):
    import asyncio
    client = fake_http()
    ok, _ = asyncio.run(client.update("track_1", {"title": "已绑定", "flag": True}))
    assert ok
    call = _FakeClient.calls[0]
    assert call["method"] == "PUT"
    assert call["url"].endswith("/v1.0/card/instances")
    assert call["json"]["cardData"]["cardParamMap"] == {"title": "已绑定", "flag": "true"}
    assert call["json"]["cardUpdateOptions"] == {"updateCardDataByKey": True}


def test_deliver_payload(fake_http):
    import asyncio
    client = fake_http()
    ok, _ = asyncio.run(client.deliver("track_1", conversation_id="cid1",
                                       conversation_type="1", staff_id="staff_9"))
    assert ok
    body = _FakeClient.calls[0]["json"]
    assert body["outTrackId"] == "track_1" and body["userIdType"] == 1
    assert body["openSpaceId"] == "dtv1.card//IM_ROBOT.staff_9"


def test_create_and_deliver_stops_on_failure(monkeypatch):
    import asyncio
    client = cards_mod.DingtalkCardClient("app", "sec", token_provider=lambda: "t")

    async def _bad(*a, **kw):
        return False, {"error": "403 no permission"}

    monkeypatch.setattr(client, "_request", _bad)
    ok, data = asyncio.run(client.create_and_deliver(
        "tpl", "track", {}, conversation_id="cid", staff_id="u"))
    assert ok is False and "403" in str(data)

def test_card_callback_num_only_becomes_digit_command():
    fr = _frame({"action": "select", "num": 3})
    assert card_callback_to_inbound(fr) is None
    msg = card_callback_to_inbound(fr, chat_resolver=lambda tid: "cidRESOLVED")
    assert msg is not None
    assert msg.command_text == "3"
    assert msg.source.chat_id == "cidRESOLVED"


def test_card_callback_resolver_not_used_when_chat_present():
    msg = card_callback_to_inbound(
        _frame({"action": "select", "num": 1, "chat": "cidFromParams"}),
        chat_resolver=lambda tid: "cidWRONG")
    assert msg is not None and msg.source.chat_id == "cidFromParams"


def test_stringify_params_serializes_non_strings():
    assert cards_mod.stringify_params({"a": 1, "b": True, "c": "x", "d": {"k": 1}}) == {
        "a": "1", "b": "true", "c": "x", "d": '{"k": 1}'}



def test_outbound_card_cache_then_db_fallback(monkeypatch):
    from src.domains.runtime.im.engine import outbound_cards as oc
    oc._clear_cache()
    monkeypatch.setattr(oc, "_save_sync", lambda *a, **k: None)
    store = {}

    def _fake_load(tid):
        return store.get(tid)

    monkeypatch.setattr(oc, "_load_sync", _fake_load)
    oc.remember("track_1", chat_id="cidYkV5", chat_type="1", sender_id="staff_1",
                installation_id="inst_1", template_id="tpl")
    assert oc.lookup_chat("track_1") == "cidYkV5"
    oc._clear_cache()
    store["track_1"] = {"chat_id": "cidYkV5"}
    assert oc.lookup_chat("track_1") == "cidYkV5"
    assert oc.lookup_chat("nope") == ""
    assert oc.lookup_chat("") == ""


def test_outbound_card_persist_failure_does_not_raise(monkeypatch):
    from src.domains.runtime.im.engine import outbound_cards as oc
    oc._clear_cache()

    def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(oc, "_save_sync", _boom)
    oc.remember("track_2", chat_id="cid")
    assert oc.lookup_chat("track_2") == "cid"


def test_channel_outbound_card_table_exists(tmp_path):
    import importlib.util
    from pathlib import Path
    import sqlite3
    mig = _repo_root() / "scripts" / "migrations" / "001_channel_tables.py"
    spec = importlib.util.spec_from_file_location("mig001_test", mig)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    conn = sqlite3.connect(tmp_path / "t.db")
    mod.ensure_channel_tables(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(grape_t_channel_outbound_card)")]
    assert {"out_track_id", "installation_id", "channel_chat_id", "chat_type",
            "sender_staff_id", "card_template_id"} <= set(cols)
    conn.execute("INSERT INTO grape_t_channel_outbound_card (out_track_id, installation_id, "
                 "channel_chat_id, chat_type) VALUES ('t1','i1','cid','1')")
    conn.commit()
    assert conn.execute("SELECT channel_chat_id FROM grape_t_channel_outbound_card "
                        "WHERE out_track_id='t1'").fetchone()[0] == "cid"


def test_out_track_id_of_frame():
    from src.domains.runtime.im.adapters.dingtalk.inbound import out_track_id_of
    assert out_track_id_of(_frame({"action": "cancel", "chat": "c"})) == "grape-inst-abc123"
    assert out_track_id_of({"headers": {}}) == ""



class _StubCardClient:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    async def create_and_deliver(self, template_id, out_track_id, card_data, **kw):
        self.calls.append({"template_id": template_id, "out_track_id": out_track_id,
                           "card_data": card_data, **kw})
        return (self.ok, {} if self.ok else {"error": "403"})


def _register_chat(chat, staff_id="staff_1", chat_type="1"):
    from src.domains.runtime.im.adapters.dingtalk.outbound import default_webhook_registry
    default_webhook_registry().register(chat, "https://wh", staff_id=staff_id,
                                        chat_type=chat_type)


def test_interactive_mode_sends_template_and_remembers(monkeypatch):
    import asyncio
    from src.domains.runtime.im.adapters.dingtalk.outbound import DingtalkSender
    from src.domains.runtime.im.engine import outbound_cards as oc
    from src.domains.runtime.im.channel.message import OutboundMessage
    oc._clear_cache()
    _register_chat("cid_inter_1")
    client = _StubCardClient()
    sender = DingtalkSender(lambda *a, **k: "t", lambda *a, **k: "m",
                            lambda *a, **k: "ac", card_mode="interactive",
                            card_template_id="tpl_1", card_client=client)
    out = OutboundMessage(chat_id="cid_inter_1", text="**📁 选择仓库**\n1. a\n2. b",
                          metadata={"kind": "card", "title": "选择仓库"})
    res = asyncio.run(sender.send(out))
    assert res.ok
    call = client.calls[0]
    assert call["template_id"] == "tpl_1"
    assert call["conversation_id"] == "cid_inter_1"
    assert call["conversation_type"] == "1" and call["staff_id"] == "staff_1"
    assert call["card_data"]["body_md"] == "**📁 选择仓库**  \n1. a  \n2. b"
    assert call["card_data"]["title"] == "选择仓库"
    assert oc.lookup_chat(call["out_track_id"]) == "cid_inter_1"


def test_interactive_failure_falls_back_to_action_card(monkeypatch):
    import asyncio
    from src.domains.runtime.im.adapters.dingtalk.outbound import DingtalkSender
    from src.domains.runtime.im.channel.message import OutboundMessage
    _register_chat("cid_inter_2")
    calls = []
    async def _ac(chat_id, title, text, btns=None, **kw):
        calls.append(("card", title, text, list(btns or [])))
        return "ac_mid"
    client = _StubCardClient(ok=False)
    sender = DingtalkSender(lambda *a, **k: "t", lambda *a, **k: "m", _ac,
                            card_mode="interactive", card_template_id="tpl_1",
                            card_client=client)
    out = OutboundMessage(chat_id="cid_inter_2", text="hi",
                          metadata={"kind": "card", "title": "T"})
    res = asyncio.run(sender.send(out))
    assert res.ok and res.message_id == "ac_mid"
    assert calls and calls[0][0] == "card"


def test_interactive_skipped_without_staff_id(monkeypatch):
    import asyncio
    from src.domains.runtime.im.adapters.dingtalk.outbound import DingtalkSender
    from src.domains.runtime.im.channel.message import OutboundMessage
    client = _StubCardClient()
    ac = []
    async def _ac(chat_id, title, text, btns=None, **kw):
        ac.append(1)
        return "ac_mid"
    sender = DingtalkSender(lambda *a, **k: "t", lambda *a, **k: "m", _ac,
                            card_mode="interactive", card_template_id="tpl_1",
                            card_client=client)
    out = OutboundMessage(chat_id="cid_never_registered", text="hi",
                          metadata={"kind": "card"})
    res = asyncio.run(sender.send(out))
    assert client.calls == [] and ac
    assert res.ok


def test_interactive_does_not_touch_plain_text():
    import asyncio
    from src.domains.runtime.im.adapters.dingtalk.outbound import DingtalkSender
    from src.domains.runtime.im.channel.message import OutboundMessage
    client = _StubCardClient()
    texts = []
    async def _t(chat_id, text):
        texts.append(text); return "mid"
    sender = DingtalkSender(_t, _t, lambda *a, **k: "ac", card_mode="interactive",
                            card_template_id="tpl_1", card_client=client)
    res = asyncio.run(sender.send(OutboundMessage(chat_id="cid_x", text="普通一句话")))
    assert res.ok and client.calls == [] and texts == ["普通一句话"]



def test_dingtalk_card_mode_decision(monkeypatch, tmp_path):
    from src.domains.runtime.im import engine_wiring as ew
    switch = tmp_path / "card_mode"
    monkeypatch.setenv("GRAPE_DINGTALK_CARD_MODE_FILE", str(switch))
    monkeypatch.delenv("GRAPE_DINGTALK_CARD_MODE", raising=False)

    cfg = {"dingtalk_cards": {"card": "tpl_1"}, "cards_enabled": True}
    assert ew.dingtalk_card_mode(cfg) == ("action_card", "tpl_1")

    switch.write_text("interactive", encoding="utf-8")
    assert ew.dingtalk_card_mode(cfg) == ("interactive", "tpl_1")
    assert ew.dingtalk_card_mode({"dingtalk_cards": {"card": "tpl_1"}}) == ("action_card", "tpl_1")
    assert ew.dingtalk_card_mode({}) == ("action_card", "")
    assert ew.dingtalk_card_mode({"dingtalk_cards": "bad"}) == ("action_card", "")


def test_card_setup_view():
    from src.domains.runtime.routes.im import _card_setup_view
    v = _card_setup_view("inst_1", {"dingtalk_cards": {"card": "tpl"}, "cards_enabled": True})
    assert v["mode"] == "interactive" and v["configured"] and v["enabled"]
    v = _card_setup_view("inst_1", {"dingtalk_cards": {"card": "tpl"}})
    assert v["mode"] == "action_card" and v["configured"] and not v["enabled"]
    v = _card_setup_view("inst_1", {})
    assert v["mode"] == "action_card" and not v["configured"]
