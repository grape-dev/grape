import asyncio
import logging
from types import SimpleNamespace

import pytest

from src.domains.runtime.im.channel import (
    CancelContext, Channel, ChannelConfig, ChannelError,
    ChannelRegistrationConflict,
    OutboundMessage, SendResult, Type,
)
from src.domains.runtime.im.channel.registry import ChannelRegistry as Registry
from src.domains.runtime.im.engine import supervisor as supervisor_mod
from src.domains.runtime.im.engine.metrics import EngineMetrics
from src.domains.runtime.im.engine.supervisor import (
    BACKOFF_MAX, REGISTER_CONFLICT_ALERT_AFTER, REGISTER_CONFLICT_BACKOFF_MAX,
    Supervisor, next_backoff,
)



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
        return {}

    def list_expired_or_unheld(self, cursor="", limit=100):
        return []


class ConflictChannel(Channel):

    attempts = 0

    def __init__(self, cfg: ChannelConfig):
        self.cfg = cfg

    def type(self) -> Type:
        return Type.FEISHU

    async def connect(self, ctx: CancelContext) -> None:
        type(self).attempts += 1
        raise ChannelRegistrationConflict(
            "feishu ws register conflict: close_code=3001 (registered) too many connections")

    async def disconnect(self) -> None:
        return None

    async def send(self, out: OutboundMessage) -> SendResult:
        return SendResult(ok=False)


class IdleChannel(Channel):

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


class Capture(logging.Handler):

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def text(self, level=logging.DEBUG):
        return "\n".join(
            r.getMessage() for r in self.records if r.levelno >= level)


@pytest.fixture
def captured():
    handler = Capture()
    logger = supervisor_mod.log
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


@pytest.fixture
def delays(monkeypatch):
    recorded = []

    async def _fake_sleep(delay: float) -> None:
        recorded.append(delay)
        await asyncio.sleep(0)

    monkeypatch.setattr(supervisor_mod, "_backoff_sleep", _fake_sleep)
    return recorded


def _supervisor(metrics, installations, channel_cls, leases=None):
    registry = Registry()
    registry.register(Type.FEISHU, channel_cls)

    async def provider():
        return list(installations())

    sup = Supervisor(
        registry=registry, instance_id="r1",
        lease_store=leases if leases is not None else FakeLeaseStore(),
        installation_provider=provider, metrics=metrics,
    )
    sup._running = True
    sup.instances = ["r1"]
    return sup


def _inst(inst_id: str, app_id: str = "app-1"):
    return {
        "installation_id": inst_id,
        "channel_type": "feishu",
        "scope": "user",
        "config": {"app_id": app_id, "app_secret": "sec"},
    }


async def _drive(sup, attempts, timeout=3.0):
    await sup._scan_once()

    async def _poll():
        while ConflictChannel.attempts < attempts:
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout=timeout)


async def _cancel_runs(sup):
    sup._running = False
    for task in list(sup._run_tasks.values()):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    sup._run_tasks.clear()



def test_register_conflict_attributed_not_unexpected_crash(captured, delays):
    ConflictChannel.attempts = 0
    metrics = EngineMetrics()
    sup = _supervisor(metrics, lambda: [_inst("app-1")], ConflictChannel)

    async def scenario():
        try:
            await _drive(sup, attempts=3)
        finally:
            await _cancel_runs(sup)

    asyncio.run(scenario())

    assert metrics.flap_by_cause["ws_register_conflict"] == 3
    assert metrics.flap_by_cause["ws_transport"] == 0
    assert metrics.reconnects == 3
    text = captured.text(logging.WARNING)
    assert "registration conflict" in text
    assert "crashed (unexpected)" not in captured.text(logging.DEBUG)


def test_register_conflict_escalates_to_error_alert(captured, delays):
    ConflictChannel.attempts = 0
    metrics = EngineMetrics()
    sup = _supervisor(metrics, lambda: [_inst("app-1")], ConflictChannel)

    async def scenario():
        try:
            await _drive(sup, attempts=REGISTER_CONFLICT_ALERT_AFTER)
        finally:
            await _cancel_runs(sup)

    asyncio.run(scenario())

    escalations = [
        r for r in captured.records
        if r.levelno >= logging.ERROR and "registration conflict escalated" in r.getMessage()
    ]
    assert escalations
    assert any(
        f"consecutive={REGISTER_CONFLICT_ALERT_AFTER}" in r.getMessage()
        for r in escalations
    )
    assert "registration conflict: inst=app-1" in captured.text(logging.WARNING)



def test_conflict_backoff_breaks_legacy_15s_cap(captured, delays):
    ConflictChannel.attempts = 0
    sup = _supervisor(EngineMetrics(), lambda: [_inst("app-1")], ConflictChannel)

    async def scenario():
        try:
            await _drive(sup, attempts=4)
        finally:
            await _cancel_runs(sup)

    asyncio.run(scenario())

    assert delays[0] >= supervisor_mod.REGISTER_CONFLICT_BACKOFF_MIN
    assert delays[:4] == sorted(delays[:4])
    assert max(delays) > BACKOFF_MAX
    assert max(delays) <= REGISTER_CONFLICT_BACKOFF_MAX


def test_next_backoff_caps_per_cause():
    assert next_backoff(2.0) == 4.0
    assert next_backoff(BACKOFF_MAX) == BACKOFF_MAX
    assert next_backoff(5.0, register_conflict=True) == 10.0
    assert next_backoff(160.0, register_conflict=True) == REGISTER_CONFLICT_BACKOFF_MAX
    assert next_backoff(REGISTER_CONFLICT_BACKOFF_MAX, register_conflict=True) == \
        REGISTER_CONFLICT_BACKOFF_MAX



def test_duplicate_app_id_keeps_single_registration(captured):
    built = []

    def factory(cfg):
        built.append(cfg.installation_id)
        return IdleChannel(cfg)

    leases = FakeLeaseStore()
    installs = [_inst("inst-a"), _inst("inst-b")]
    sup = _supervisor(EngineMetrics(), lambda: installs, factory, leases=leases)

    async def scenario():
        try:
            await sup._scan_once()
            await asyncio.sleep(0)
        finally:
            await _cancel_runs(sup)

    asyncio.run(scenario())

    assert built == ["inst-a"]
    assert len(sup._channels) == 1
    assert len(leases.acquired) == 1
    assert "duplicate app installation" in captured.text(logging.WARNING)
    assert "inst-b" in captured.text(logging.WARNING)


def test_same_installation_rescan_is_not_treated_as_duplicate(captured):
    built = []

    def factory(cfg):
        built.append(cfg.installation_id)
        return IdleChannel(cfg)

    sup = _supervisor(EngineMetrics(), lambda: [_inst("inst-a")], factory)

    async def scenario():
        try:
            await sup._scan_once()
            await sup._scan_once()
            await asyncio.sleep(0)
        finally:
            await _cancel_runs(sup)

    asyncio.run(scenario())

    assert built == ["inst-a"]
    assert len(sup._channels) == 1


def test_skipped_duplicate_takes_over_after_owner_released(captured):
    built = []

    def factory(cfg):
        built.append(cfg.installation_id)
        return IdleChannel(cfg)

    state = {"installs": [_inst("inst-a"), _inst("inst-b")]}
    sup = _supervisor(EngineMetrics(), lambda: state["installs"], factory)

    async def scenario():
        try:
            await sup._scan_once()
            await asyncio.sleep(0)
            state["installs"] = [_inst("inst-b")]
            await sup._scan_once()
            await sup._scan_once()
            await asyncio.sleep(0)
        finally:
            await _cancel_runs(sup)

    asyncio.run(scenario())

    assert built == ["inst-a", "inst-b"]
    assert list(sup._channels) == ["inst-b"]




class FakeClock:

    def __init__(self, now: float = 1000.0):
        self.now = now

    def monotonic(self) -> float:
        return self.now


class ScriptedChannel(Channel):

    script: list = []
    attempts = 0
    clock: FakeClock | None = None

    def __init__(self, cfg: ChannelConfig):
        self.cfg = cfg

    def type(self) -> Type:
        return Type.FEISHU

    async def connect(self, ctx: CancelContext) -> None:
        i = type(self).attempts
        type(self).attempts += 1
        step = type(self).script[min(i, len(type(self).script) - 1)]
        clock = type(self).clock
        assert clock is not None
        if step == "healthy_drop":
            clock.now += 120.0
            raise ChannelError("ws closed: app-1 close_code=1006")
        clock.now += 0.01
        raise ChannelRegistrationConflict(
            "feishu ws register conflict: close_code=3001 (registered) too many connections")

    async def disconnect(self) -> None:
        return None

    async def send(self, out: OutboundMessage) -> SendResult:
        return SendResult(ok=True)


def test_conflict_counters_reset_after_healthy_session(captured, delays, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(supervisor_mod, "time", SimpleNamespace(monotonic=clock.monotonic))
    ScriptedChannel.attempts = 0
    ScriptedChannel.clock = clock
    ScriptedChannel.script = ["conflict"] * 4 + ["healthy_drop", "conflict"]

    sup = _supervisor(EngineMetrics(), lambda: [_inst("app-1")], ScriptedChannel)

    async def scenario():
        try:
            await sup._scan_once()

            async def _poll():
                while len(delays) < 6:
                    await asyncio.sleep(0)

            await asyncio.wait_for(_poll(), timeout=3.0)
        finally:
            await _cancel_runs(sup)

    asyncio.run(scenario())

    conflict_logs = [r for r in captured.records
                     if "registration conflict" in r.getMessage()]
    assert conflict_logs, "应记录并发注册冲突日志"
    last = conflict_logs[-1]
    assert last.levelno == logging.WARNING
    assert "consecutive=1" in last.getMessage()
    assert "registration conflict escalated" not in captured.text(logging.ERROR)
    assert delays[-1] == supervisor_mod.REGISTER_CONFLICT_BACKOFF_MIN




def test_app_identity_ignores_legacy_token_and_covers_wecom_bot_id():
    assert supervisor_mod.app_identity({"token": "legacy-secret"}) == ""
    assert supervisor_mod.app_identity({"app_id": "cli_abc123456"}) == "cli_abc123456"
    assert supervisor_mod.app_identity({"bot_id": "wecom-bot"}) == "wecom-bot"
    assert supervisor_mod.app_identity({"ilink_bot_id": "ilink-1"}) == "ilink-1"
    assert supervisor_mod.app_identity({"bot_token": "123:abc"}) == "123:abc"
    assert supervisor_mod.app_identity({}) == ""


def test_app_log_ref_digests_non_public_app_refs():
    ref = supervisor_mod._app_log_ref
    assert ref("cli_abc123456", "feishu") == "cli_abc123456"
    assert ref("dingabc123456", "dingtalk") == "dingabc123456"
    for value, kind in (("wecom-bot", "wecom"),
                        ("ilink-1", "wechat"),
                        ("xoxb-123456", "slack"),
                        ("123456:abcdef", "telegram"),
                        ("legacy-secret", "feishu")):
        out = ref(value, kind)
        assert out.startswith(f"{kind}:"), out
        assert value not in out, out
        assert len(out.split(":", 1)[1]) == 12
    assert ref("", "feishu") == ""
