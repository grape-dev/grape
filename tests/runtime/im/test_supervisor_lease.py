import asyncio

from src.domains.runtime.im.channel import (
    CancelContext, Channel, ChannelConfig, OutboundMessage,
    PermanentChannelError, SendResult, Type,
)
from src.domains.runtime.im.engine.lease import lease_key
from src.domains.runtime.im.channel.registry import ChannelRegistry as Registry
from src.domains.runtime.im.engine.supervisor import Supervisor


class FakeLeaseStore:

    def __init__(self):
        self.acquired = []
        self.released = []

    def try_acquire(self, key, steal_after=60, instance_timeout=45.0):
        self.acquired.append(key)
        return f"tok:{key}"

    def renew(self, key, token):
        return True

    def release(self, key, token):
        self.released.append((key, token))

    def batch_renew(self, held):
        return []

    def list_expired_or_unheld(self, cursor="", limit=100):
        return []


class FakeChannel(Channel):
    def __init__(self, cfg: ChannelConfig):
        self.cfg = cfg

    def type(self) -> Type:
        return Type.FEISHU

    async def connect(self, ctx: CancelContext) -> None:
        raise PermanentChannelError("invalid credential")

    async def disconnect(self) -> None:
        return None

    async def send(self, out: OutboundMessage) -> SendResult:
        return SendResult(ok=False)


def _supervisor(leases):
    registry = Registry()
    registry.register(Type.FEISHU, FakeChannel)

    async def provider():
        return [{
            "installation_id": "app-1",
            "channel_type": "feishu",
            "scope": "user",
            "config": {"app_id": "app-1", "app_secret": "x"},
        }]

    return Supervisor(
        registry=registry, instance_id="r1", lease_store=leases,
        installation_provider=provider,
    )


def test_lease_acquire_uses_lease_key_contract():
    leases = FakeLeaseStore()
    sup = _supervisor(leases)
    sup._running = True

    async def scenario():
        await sup._scan_once()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    expected_key = lease_key("app-1", "feishu")
    assert leases.acquired == [expected_key]
    assert leases.released == [(expected_key, f"tok:{expected_key}")]


def test_graceful_yield_releases_lease():
    leases = FakeLeaseStore()
    sup = _supervisor(leases)
    sup._running = True

    async def scenario():
        await sup._scan_once()
        await asyncio.sleep(0.05)
        sup.instances = ["other"]
        sup._fingerprints.clear()
        await sup._scan_once()

    asyncio.run(scenario())
    expected_key = lease_key("app-1", "feishu")
    assert leases.released == [(expected_key, f"tok:{expected_key}")]


class _RecordingChannel(Channel):

    def __init__(self, cfg: ChannelConfig):
        self.cfg = cfg

    def type(self) -> Type:
        return self.cfg.type

    async def connect(self, ctx: CancelContext) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def send(self, out: OutboundMessage) -> SendResult:
        return SendResult(ok=True)


def test_channel_type_change_rebuilds_with_new_adapter():
    built: list = []
    registry = Registry()

    def factory(cfg: ChannelConfig):
        built.append(cfg.type)
        return _RecordingChannel(cfg)

    registry.register(Type.FEISHU, factory)
    registry.register(Type.WECHAT, factory)
    state = {"type": "feishu"}

    async def provider():
        return [{
            "installation_id": "inst-1",
            "channel_type": state["type"],
            "scope": "user",
            "config": {"app_id": "inst-1", "app_secret": "t"},
        }]

    sup = Supervisor(registry=registry, instance_id="r1",
                     lease_store=FakeLeaseStore(), installation_provider=provider)
    sup._running = True

    async def scenario():
        await sup._scan_once()
        await asyncio.sleep(0.02)
        assert sup._channels["inst-1"][0].cfg.type == Type.FEISHU
        state["type"] = "wechat"
        await sup._scan_once()
        await asyncio.sleep(0.02)

    asyncio.run(scenario())
    assert built == [Type.FEISHU, Type.WECHAT]
    assert sup._channels["inst-1"][0].cfg.type == Type.WECHAT


def test_fingerprint_ignores_runtime_cursor():
    from src.domains.runtime.im.engine.supervisor import fingerprint

    base = {"app_id": "a", "app_secret": "s", "cursor": "c1"}
    next_cursor = {"app_id": "a", "app_secret": "s", "cursor": "c2"}
    rotated = {"app_id": "a", "app_secret": "s2", "cursor": "c2"}
    assert fingerprint(base) == fingerprint(next_cursor)
    assert fingerprint(base) != fingerprint(rotated)


def test_kick_wakes_scan_wait_immediately():
    leases = FakeLeaseStore()
    rounds = []

    async def provider():
        rounds.append(1)
        return []

    sup = Supervisor(
        registry=Registry(), instance_id="r1", lease_store=leases,
        installation_provider=provider, scan_interval=3600.0,
    )

    async def scenario():
        await sup.start()
        await asyncio.sleep(0.05)
        before = len(rounds)
        assert sup.kick() is True
        await asyncio.sleep(0.05)
        after_kick = len(rounds)
        await sup.stop()
        return before, after_kick

    before, after_kick = asyncio.run(scenario())
    assert before >= 1
    assert after_kick > before


def test_kick_before_start_is_noop_not_error():
    sup = Supervisor(registry=Registry(), instance_id="r1",
                     installation_provider=None or (lambda: None))
    assert sup.kick() is False


class _RebindChannel(Channel):

    def __init__(self, cfg: ChannelConfig):
        self.cfg = cfg

    def type(self) -> Type:
        return Type.WECHAT

    async def connect(self, ctx: CancelContext) -> None:
        if self.cfg.raw.get("bot_token") == self.cfg.raw.get("app_id"):
            raise PermanentChannelError("binding incomplete")

    async def disconnect(self) -> None:
        return None

    async def send(self, out: OutboundMessage) -> SendResult:
        return SendResult(ok=False)


def test_rebind_same_installation_reconnects_after_config_change():
    built: list = []
    registry = Registry()

    def factory(cfg: ChannelConfig):
        built.append(cfg.raw)
        return _RebindChannel(cfg)

    registry.register(Type.WECHAT, factory)
    state = {"config": {"app_id": "app-1", "bot_token": "app-1"}}

    async def provider():
        return [{
            "installation_id": "inst-1",
            "channel_type": "wechat",
            "scope": "user",
            "config": dict(state["config"]),
        }]

    sup = Supervisor(registry=registry, instance_id="r1",
                     lease_store=FakeLeaseStore(), installation_provider=provider)
    sup._running = True

    async def scenario():
        await sup._scan_once()
        await asyncio.sleep(0.05)
        assert "inst-1" in sup._revoked
        await sup._scan_once()
        await asyncio.sleep(0.02)
        assert len(built) == 1
        state["config"] = {"app_id": "app-1", "bot_token": "wx-real-token"}
        await sup._scan_once()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert len(built) == 2
