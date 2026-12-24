import asyncio
import base64
import json
import os

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from src.domains.runtime.im.adapters.wecom.channel import WecomChannel
from src.domains.runtime.im.adapters.wecom.outbound import WecomReplyRegistry, WecomSender, WecomTransport
from src.domains.runtime.im.adapters.wecom.resolvers import WecomMediaResolver
from src.domains.runtime.im.channel.channel import (
    CancelContext,
    ChannelConfig,
    ChannelError,
    PermanentChannelError,
)
from src.domains.runtime.im.channel.types import ChatType, Scope, MsgType, Type



def _msg_frame(msgid="mid_1", chattype="single", chatid="", text="你好",
               msgtype="text", extra=None):
    body = {"msgid": msgid, "aibotid": "bot_x", "chattype": chattype,
            "from": {"userid": "zhangsan"}, "msgtype": msgtype}
    if chatid:
        body["chatid"] = chatid
    if msgtype == "text":
        body["text"] = {"content": text}
    body.update(extra or {})
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": f"req-{msgid}"},
            "body": json.dumps(body, ensure_ascii=False)}


def _disconnect_frame():
    return {"cmd": "aibot_event_callback", "headers": {"req_id": "req-dc"},
            "body": json.dumps({"msgid": "evt_dc", "msgtype": "event",
                                "event": {"eventtype": "disconnected_event"}})}


def _ack(req_id, errcode=0):
    return {"headers": {"req_id": req_id}, "errcode": errcode, "errmsg": "ok"}


def _encrypt(plain: bytes, aeskey_b64: str) -> bytes:
    key = base64.b64decode(aeskey_b64.replace("-", "+").replace("_", "/") + "==")
    key = key[:32]
    pad = 32 - (len(plain) % 32)
    padded = plain + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return enc.update(padded) + enc.finalize()



class FakeWS:

    def __init__(self, seed=(), subscribe_errcode=0, auto_ack=True):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.sent: list = []
        self.subscribe_errcode = subscribe_errcode
        self.auto_ack = auto_ack
        self.closed = False
        for frame in seed:
            self.queue.put_nowait(json.dumps(frame, ensure_ascii=False))
        self.recv_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        self.recv_calls += 1
        return await self.queue.get()

    async def send(self, data):
        frame = json.loads(data)
        self.sent.append(frame)
        if not self.auto_ack:
            return
        req_id = (frame.get("headers") or {}).get("req_id", "")
        cmd = frame.get("cmd")
        if cmd == "aibot_subscribe":
            self.queue.put_nowait(json.dumps(
                _ack(req_id, self.subscribe_errcode), ensure_ascii=False))
        elif cmd in ("ping", "pong"):
            self.queue.put_nowait(json.dumps(_ack(req_id), ensure_ascii=False))
        else:
            self.queue.put_nowait(json.dumps(_ack(req_id), ensure_ascii=False))

    async def close(self):
        self.closed = True


class FakeConnect:
    def __init__(self, ws):
        self._ws = ws
        self.urls: list = []

    def __call__(self, url):
        self.urls.append(url)
        return self._ws


class FakeResolver(WecomMediaResolver):

    def __init__(self, blobs=None):
        super().__init__(http_get=self._get)
        self._blobs = dict(blobs or {})

    async def _get(self, url):
        return self._blobs[url]


class Recorder:
    def __init__(self):
        self.messages: list = []

    async def __call__(self, ctx, msg):
        self.messages.append(msg)
        return None


def _cfg(raw=None, handler=None, scope=Scope.USER):
    base = {"app_id": "bot_x", "app_secret": "sec_x"}
    base.update(raw or {})
    return ChannelConfig(type=Type.WECOM, raw=base, scope=scope,
                         inbound_handler=handler)


def _channel(ws, handler, resolver=None, cfg_raw=None, lease=None):
    cfg = _cfg(cfg_raw, handler)
    transport = WecomTransport("bot_x")
    registry = WecomReplyRegistry()
    media = resolver or WecomMediaResolver()
    ch = WecomChannel(cfg, WecomSender(transport, registry), transport=transport,
                      reply_registry=registry, media_resolver=media,
                      ws_connect=FakeConnect(ws), lease_checker=lease)
    return ch, transport, registry


async def _drain(seconds=0.15):
    await asyncio.sleep(seconds)



def test_golden_message_flow_dispatches_translated_inbound():
    async def run():
        ws = FakeWS([_msg_frame(text="你好 grape")])
        rec = Recorder()
        ch, transport, registry = _channel(ws, rec)
        ctx = CancelContext()
        task = asyncio.create_task(ch.connect(ctx))
        await _drain()
        ctx.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (ChannelError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return ws, rec, ch, registry

    ws, rec, ch, registry = asyncio.run(run())
    assert ch.subscribed is True
    assert len(rec.messages) == 1
    msg = rec.messages[0]
    assert msg.source.channel_type is Type.WECOM
    assert msg.source.chat_type is ChatType.P2P
    assert msg.source.chat_id == "zhangsan"
    assert msg.text == "你好 grape"
    subs = [f for f in ws.sent if f.get("cmd") == "aibot_subscribe"]
    assert len(subs) == 1
    assert subs[0]["body"] == {"bot_id": "bot_x", "secret": "sec_x"}
    assert registry.reply_req_id("zhangsan") == "req-mid_1"


def test_subscribe_rejected_with_bad_credentials_is_permanent():
    async def run():
        ws = FakeWS([], subscribe_errcode=40001)
        ch, _, _ = _channel(ws, Recorder())
        with pytest.raises(PermanentChannelError):
            await ch.connect(CancelContext())

    asyncio.run(run())


def test_subscribe_ack_timeout_is_retryable_error():
    async def run():
        ws = FakeWS([], auto_ack=False)
        ch, _, _ = _channel(ws, Recorder(), cfg_raw={"subscribe_timeout": 0.05})
        with pytest.raises(ChannelError) as exc:
            await ch.connect(CancelContext())
        assert not isinstance(exc.value, PermanentChannelError)

    asyncio.run(run())


def test_ping_keepalive_is_sent_periodically():
    async def run():
        ws = FakeWS([_msg_frame()])
        ch, _, _ = _channel(ws, Recorder(), cfg_raw={"ping_interval": 0.02})
        ctx = CancelContext()
        task = asyncio.create_task(ch.connect(ctx))
        await _drain(0.2)
        ctx.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (ChannelError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return ws

    ws = asyncio.run(run())
    assert any(f.get("cmd") == "ping" for f in ws.sent)


def test_read_timeout_raises_channel_error():
    async def run():
        ws = FakeWS([])
        ch, _, _ = _channel(ws, Recorder(), cfg_raw={"read_timeout": 0.05})
        with pytest.raises(ChannelError) as exc:
            await ch.connect(CancelContext())
        assert "read timeout" in str(exc.value)

    asyncio.run(run())


def test_disconnected_event_keeps_socket_first_time():
    async def run():
        ws = FakeWS([_disconnect_frame()])
        rec = Recorder()
        ch, _, _ = _channel(ws, rec)
        ctx = CancelContext()
        task = asyncio.create_task(ch.connect(ctx))
        await _drain()
        assert not task.done(), "首发被踢事件不应让连接退出"
        assert ch._kicks_this_conn == 1
        ws.queue.put_nowait(json.dumps(_msg_frame(msgid="mid_after_kick")))
        await _drain()
        assert any(m.message_id == "mid_after_kick" for m in rec.messages)
        ctx.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (ChannelError, asyncio.TimeoutError, asyncio.CancelledError):
            pass

    asyncio.run(run())


def test_second_disconnect_event_on_same_conn_reconnects():
    async def run():
        ws = FakeWS([_disconnect_frame(), _disconnect_frame()])
        ch, _, _ = _channel(ws, Recorder())
        with pytest.raises(ChannelError) as exc:
            await ch.connect(CancelContext())
        assert "kicked" in str(exc.value)
        assert ch._kicks_this_conn == 2

    asyncio.run(run())


def test_bad_frame_does_not_kill_receive_loop():
    async def run():
        ws = FakeWS([], )
        ws.queue.put_nowait("not-a-json")
        ws.queue.put_nowait(json.dumps(_msg_frame(msgid="mid_ok")))
        rec = Recorder()
        ch, _, _ = _channel(ws, rec)
        ctx = CancelContext()
        task = asyncio.create_task(ch.connect(ctx))
        await _drain()
        ctx.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (ChannelError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return rec, ch

    rec, ch = asyncio.run(run())
    assert ch.parse_fail >= 1
    assert len(rec.messages) == 1


def test_duplicate_msgid_is_deduplicated():
    async def run():
        ws = FakeWS([_msg_frame(msgid="mid_dup"), _msg_frame(msgid="mid_dup")])
        rec = Recorder()
        ch, _, _ = _channel(ws, rec)
        ctx = CancelContext()
        task = asyncio.create_task(ch.connect(ctx))
        await _drain()
        ctx.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (ChannelError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return rec

    rec = asyncio.run(run())
    assert len(rec.messages) == 1


def test_media_is_downloaded_and_decrypted_at_frame_time():
    plain = b"\x89PNG\r\n\x1a\n fake png body"
    aeskey = base64.b64encode(os.urandom(32)).decode()
    url = "https://cos.example/x.png"
    cipher = _encrypt(plain, aeskey)
    frame = _msg_frame(msgtype="image",
                       extra={"image": {"url": url, "aeskey": aeskey}})

    async def run():
        ws = FakeWS([frame])
        rec = Recorder()
        resolver = FakeResolver({url: cipher})
        ch, _, _ = _channel(ws, rec, resolver=resolver)
        ctx = CancelContext()
        task = asyncio.create_task(ch.connect(ctx))
        await _drain()
        ctx.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (ChannelError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return rec, resolver, ch

    rec, resolver, ch = asyncio.run(run())
    msg = rec.messages[0]
    assert msg.type is MsgType.IMAGE
    key = msg.media_refs[0].storage_key
    assert key.startswith("wecom:")
    assert resolver.cache.get(key) == plain
    assert ch.media_cache.get(key) == plain


def test_lease_mismatch_returns_without_connecting():
    async def run():
        ws = FakeWS([_msg_frame()])
        ch, _, _ = _channel(ws, Recorder(), lease=lambda: False)
        await ch.connect(CancelContext())
        return ws

    ws = asyncio.run(run())
    assert ws.sent == []


def test_missing_credentials_is_permanent_error():
    async def run():
        ws = FakeWS([])
        cfg = _cfg({"app_id": "", "app_secret": ""}, Recorder())
        transport = WecomTransport("")
        ch = WecomChannel(cfg, WecomSender(transport), transport=transport,
                          ws_connect=FakeConnect(ws))
        with pytest.raises(PermanentChannelError):
            await ch.connect(CancelContext())

    asyncio.run(run())


def test_group_message_routes_by_chatid():
    async def run():
        ws = FakeWS([_msg_frame(chattype="group", chatid="chat_9", text="@bot 帮我看看")])
        rec = Recorder()
        ch, _, registry = _channel(ws, rec)
        ctx = CancelContext()
        task = asyncio.create_task(ch.connect(ctx))
        await _drain()
        ctx.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (ChannelError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return rec, registry

    rec, registry = asyncio.run(run())
    msg = rec.messages[0]
    assert msg.source.chat_id == "chat_9"
    assert msg.text == "帮我看看"
    assert registry.chat_type("chat_9") == 2


def test_group_at_other_user_is_not_addressed_when_bot_name_configured():
    async def run():
        ws = FakeWS([_msg_frame(chattype="group", chatid="chat_9", text="@Alice 你好")])
        rec = Recorder()
        ch, _, _ = _channel(ws, rec, cfg_raw={"bot_name": "RobotA"})
        ctx = CancelContext()
        task = asyncio.create_task(ch.connect(ctx))
        await _drain()
        ctx.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (ChannelError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return rec

    rec = asyncio.run(run())
    assert rec.messages[0].addressed_to_bot is False


def test_capabilities_come_from_sender():
    ws = FakeWS([])
    ch, _, _ = _channel(ws, Recorder())
    from src.domains.runtime.im.adapters.wecom.outbound import WECOM_CAPABILITIES
    assert ch.capabilities() == WECOM_CAPABILITIES
    assert ch.type() is Type.WECOM


def test_wiring_registers_wecom_renderer_and_validator():
    from src.domains.runtime.im.channel.card import BUILTIN_CARD_RENDERERS, self_check_card_capabilities
    from src.domains.runtime.im.channel.renderers.wecom import WecomCardRenderer
    from src.domains.runtime.im.engine_wiring import _card_renderer_for, _msg_id_validator_for
    from src.domains.runtime.im.adapters.wecom.outbound import WECOM_CAPABILITIES

    assert isinstance(_card_renderer_for("wecom"), WecomCardRenderer)
    assert _msg_id_validator_for("wecom")("any-route") is True
    assert "wecom" in BUILTIN_CARD_RENDERERS
    assert self_check_card_capabilities({"wecom": WECOM_CAPABILITIES}) == []


def test_wecom_factory_goes_through_generic_channel_factory():
    from src.domains.runtime.im.engine_wiring import ImEngine

    engine = ImEngine.__new__(ImEngine)
    seen: dict = {}

    def _fake_channel_factory(cfg, channel_type, sender_cls, build_channel,
                              sender_factory=None):
        seen.update(channel_type=channel_type, sender_factory=sender_factory,
                    build_channel=build_channel, cfg=cfg)
        return "channel-stub"

    engine._channel_factory = _fake_channel_factory
    cfg = ChannelConfig(type=Type.WECOM, raw={"app_id": "bot_1", "app_secret": "sec"})
    assert engine._wecom_factory(cfg) == "channel-stub"
    assert seen["channel_type"] == "wecom"
    assert callable(seen["sender_factory"])
    channel = seen["build_channel"](cfg, "sender-stub")
    assert isinstance(channel, WecomChannel)
