import asyncio
import json

import pytest

from src.domains.runtime.im.adapters.slack.channel import (
    SlackChannel,
    default_connection_opener,
    is_permanent_credentials_error,
)
from src.domains.runtime.im.adapters.slack.outbound import SLACK_CAPABILITIES, SlackApiError, SlackClient, SlackSender
from src.domains.runtime.im.channel.capability import Capability
from src.domains.runtime.im.channel.channel import (
    CancelContext,
    ChannelConfig,
    ChannelError,
    PermanentChannelError,
)
from src.domains.runtime.im.channel.registry import ChannelRegistry
from src.domains.runtime.im.channel.types import Scope, Type

BOT = "xoxb-test-token"
APP = "xapp-test-token"


class FakeWS:

    def __init__(self, frames=(), on_send=None):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.sent: list = []
        self.on_send = on_send
        self.closed = False
        for frame in frames:
            self.queue.put_nowait(frame if isinstance(frame, str) else json.dumps(frame))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        if self.queue.empty():
            raise RuntimeError("ws closed")
        return await self.queue.get()

    async def send(self, data):
        frame = json.loads(data)
        self.sent.append(frame)
        if self.on_send is not None:
            self.on_send(frame)

    async def close(self):
        self.closed = True


class FakeOpener:
    def __init__(self, url="wss://wss-primary.slack.com/link/?ticket=x", error=None):
        self.url = url
        self.error = error
        self.calls: list = []

    async def __call__(self, app_token):
        self.calls.append(app_token)
        if self.error is not None:
            raise self.error
        return self.url


def _envelope(event=None, event_id="Ev1", envelope_id="e-1", etype="events_api"):
    payload = {
        "type": "event_callback",
        "event_id": event_id,
        "event": event or {
            "type": "app_mention", "channel": "C1", "user": "U1",
            "text": "<@U0BOT> hi", "ts": "1.1",
        },
    }
    return {"envelope_id": envelope_id, "type": etype,
            "payload": json.dumps(payload, ensure_ascii=False)}


def _channel(handler=None, **kw):
    cfg = ChannelConfig(type=Type.SLACK,
                        raw={"bot_token": BOT, "app_token": APP},
                        installation_id="inst-slack", scope=Scope.USER,
                        inbound_handler=handler)
    sender = SlackSender(SlackClient(BOT), min_interval=0.0)
    return SlackChannel(cfg, sender, **kw)


def _recorder(calls):
    async def handler(ctx, msg):
        calls.append(msg)
        return None

    return handler



async def test_ack_precedes_handler():
    calls: list = []
    order: list = []
    ch = _channel(_recorder(calls))
    ws = FakeWS(on_send=lambda frame: order.append("ack:" + frame["envelope_id"]))

    async def handler(ctx, msg):
        order.append("handle:" + (msg.text or ""))
        calls.append(msg)

    ch._cfg.inbound_handler = handler
    await ch._on_frame(CancelContext(), ws, json.dumps(_envelope()), {})
    await asyncio.sleep(0.02)
    assert order == ["ack:e-1", "handle:hi"], order
    assert ch.acked_frames == ["e-1"]
    assert len(ch.messages_handled) == 1


async def test_duplicate_event_id_dispatched_once_but_acked_twice():
    calls: list = []
    ch = _channel(_recorder(calls))
    ws = FakeWS()
    seen: dict = {}
    await ch._on_frame(CancelContext(), ws, json.dumps(_envelope(envelope_id="e-a")), seen)
    await ch._on_frame(CancelContext(), ws, json.dumps(_envelope(envelope_id="e-b")), seen)
    await asyncio.sleep(0.02)
    assert [f["envelope_id"] for f in ws.sent] == ["e-a", "e-b"]
    assert len(calls) == 1
    assert len(seen) == 1


async def test_hello_frame_marks_connected_without_ack():
    ch = _channel()
    ws = FakeWS()
    await ch._on_frame(CancelContext(), ws, json.dumps({"type": "hello", "num_connections": 1}), {})
    assert ch.hello is True
    assert ws.sent == []


async def test_disconnect_envelope_raises_channel_error():
    ch = _channel()
    ws = FakeWS()
    with pytest.raises(ChannelError):
        await ch._on_frame(CancelContext(), ws, json.dumps({"type": "disconnect", "reason": "refresh"}), {})


async def test_bad_frame_does_not_break_receive_loop():
    calls: list = []
    ch = _channel(_recorder(calls))
    ws = FakeWS()
    await ch._on_frame(CancelContext(), ws, "{not json", {})
    assert ch.parse_fail == 1
    await ch._on_frame(CancelContext(), ws, json.dumps(_envelope()), {})
    await asyncio.sleep(0.02)
    assert len(calls) == 1


async def test_interactive_envelope_becomes_command():
    calls: list = []
    ch = _channel(_recorder(calls))
    ws = FakeWS()
    payload = {"type": "block_actions", "user": {"id": "U1"}, "channel": {"id": "C1"},
               "message": {"ts": "1.9"},
               "actions": [{"action_id": "bind", "value": json.dumps({"cmd": "/bind 2"})}]}
    env = {"envelope_id": "e-card", "type": "interactive",
           "payload": json.dumps(payload, ensure_ascii=False)}
    await ch._on_frame(CancelContext(), ws, json.dumps(env), {})
    await asyncio.sleep(0.02)
    assert ws.sent[0]["envelope_id"] == "e-card"
    assert calls[0].text == "/bind 2"


async def test_unknown_envelope_type_is_acked_and_ignored():
    ch = _channel()
    ws = FakeWS()
    env = {"envelope_id": "e-slash", "type": "slash_commands",
           "payload": json.dumps({"command": "/grape"})}
    await ch._on_frame(CancelContext(), ws, json.dumps(env), {})
    await asyncio.sleep(0.01)
    assert ws.sent == [{"envelope_id": "e-slash"}]
    assert ch.messages_handled == []



async def test_connect_hello_then_closed_raises_channel_error():
    opener = FakeOpener()
    ws = FakeWS(frames=[{"type": "hello", "num_connections": 1}, _envelope()])
    ch = _channel(_recorder([]), connection_opener=opener,
                  ws_connect=lambda url: ws)
    with pytest.raises(ChannelError):
        await ch.connect(CancelContext())
    assert opener.calls == [APP]
    assert ch.hello is True
    assert ch.acked_frames == ["e-1"]


async def test_connect_missing_tokens_is_permanent():
    cfg = ChannelConfig(type=Type.SLACK, raw={}, installation_id="i1")
    ch = SlackChannel(cfg, SlackSender(SlackClient(""), min_interval=0))
    with pytest.raises(PermanentChannelError):
        await ch.connect(CancelContext())


async def test_invalid_auth_is_permanent():
    ch = _channel(connection_opener=FakeOpener(
        error=SlackApiError("apps.connections.open failed: invalid_auth")))
    with pytest.raises(PermanentChannelError):
        await ch.connect(CancelContext())


async def test_transient_open_failure_is_retryable():
    ch = _channel(connection_opener=FakeOpener(error=RuntimeError("network down")))
    with pytest.raises(ChannelError) as exc:
        await ch.connect(CancelContext())
    assert not isinstance(exc.value, PermanentChannelError)


async def test_lease_lost_returns_without_opening():
    opener = FakeOpener()
    ch = _channel(connection_opener=opener, lease_checker=lambda: False)
    assert await ch.connect(CancelContext()) is None
    assert opener.calls == []


def test_permanent_error_classification():
    assert is_permanent_credentials_error("apps.connections.open failed: invalid_auth")
    assert is_permanent_credentials_error("missing_scope")
    assert not is_permanent_credentials_error("rate limited")


async def test_disconnect_closes_socket():
    ch = _channel()
    ws = FakeWS()
    ch._ws = ws
    await ch.disconnect()
    assert ws.closed is True
    assert ch._ws is None



def test_slack_factory_builds_channel_with_full_capabilities(tmp_path):
    from src.domains.runtime.im.engine_wiring import ImEngine

    engine = ImEngine(str(tmp_path / "im.db"), registry=ChannelRegistry(),
                      lease_store=object(), scan_interval=3600)
    cfg = ChannelConfig(type=Type.SLACK,
                        raw={"app_id": BOT, "app_secret": APP},
                        installation_id="inst-slack", scope=Scope.USER)
    channel = engine._slack_factory(cfg)
    assert isinstance(channel, SlackChannel)
    caps = channel.capabilities()
    for bit in (Capability.TEXT, Capability.RICH_CARD, Capability.CARD_ACTION,
                Capability.THREAD_REPLY, Capability.MESSAGE_EDIT,
                Capability.ATTACHMENT, Capability.REACTION):
        assert caps & bit, bit
    assert cfg.raw["bot_token"] == BOT and cfg.raw["app_token"] == APP
    assert cfg.raw["app_id"] == BOT and cfg.raw["app_secret"] == APP
    assert SLACK_CAPABILITIES == caps


def test_default_connection_opener_shape():
    assert asyncio.iscoroutinefunction(default_connection_opener)
