import asyncio
import json
import logging
import sqlite3
import time
import uuid
from typing import Optional

import pytest

from src.domains.runtime.im import engine_wiring
from src.domains.runtime.im.channel.channel import CancelContext, ChannelConfig
from src.domains.runtime.im.channel.types import Type



class FakeClock:
    def __init__(self, now: Optional[float] = None):
        self.now = time.time() if now is None else now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _make_db(tmp_path, monkeypatch, name="health.db") -> str:
    from src.kernel import session_manager as SM
    path = str(tmp_path / name)
    monkeypatch.setenv("DEVOPS_DB_PATH", path)
    engine_wiring._reset_backend_cache()
    engine_wiring.run_startup_migration(path)
    SM.reset_db_connection()
    return path


@pytest.fixture()
def health_db(tmp_path, monkeypatch):
    from src.domains.runtime.im import channel_health
    from src.kernel import session_manager as SM
    path = _make_db(tmp_path, monkeypatch)
    channel_health._reset_for_tests()
    yield path
    channel_health._reset_for_tests()
    engine_wiring._reset_backend_cache()
    SM.reset_db_connection()


def _store(path):
    from src.domains.runtime.im.channel_health import ChannelHealthStore
    return ChannelHealthStore(conn_factory=lambda: sqlite3.connect(path))


class FakeMetrics:
    def __init__(self):
        self.reasons = []
        self.channel_paused = {}

    def record_degraded(self, reason=""):
        self.reasons.append(reason)

    def record_channel_paused(self, installation_id=""):
        self.channel_paused[installation_id] = self.channel_paused.get(installation_id, 0) + 1



def test_record_pause_persists_state(health_db):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    state = tracker.record_pause("inst-1", "wechat", reason="ret=-14",
                                 next_retry_at=clock.now + 3600)
    assert state["paused"] is True
    assert state["consecutive_pauses"] == 1
    assert state["alert_state"] == "pending"
    assert state["last_pause_at"]
    assert state["next_retry_at"]

    reloaded = _store(health_db).get("inst-1")
    assert reloaded is not None
    assert reloaded.paused is True
    assert reloaded.consecutive_pauses == 1
    assert reloaded.instance_id == "host-1"
    assert reloaded.last_pause_reason == "ret=-14"


def test_second_pause_within_window_fires_alert(health_db):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    alerts = []
    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock, alert_sink=lambda state, reason: alerts.append(
                                       (state["installation_id"], reason)))
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    clock.advance(3600)
    state = tracker.record_pause("inst-1", "wechat", reason="ret=-14")

    assert state["consecutive_pauses"] == 2
    assert state["alert_state"] == "firing"
    assert "consecutive" in state["alert_reason"]
    assert alerts and alerts[0][0] == "inst-1"
    assert _store(health_db).get("inst-1").alert_state == "firing"


def test_pause_after_long_recovery_resets_consecutive(health_db):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    clock.advance(3 * 3600)
    state = tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    assert state["consecutive_pauses"] == 1
    assert state["alert_state"] == "pending"


def test_all_instances_paused_within_window_alerts(health_db):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    alerts = []
    clock = FakeClock()
    tracker = ChannelHealthTracker(
        store=_store(health_db), instance_id="host-1", clock=clock,
        installations_provider=lambda: [{"installation_id": "inst-1", "channel_type": "wechat",
                                         "status": "active"},
                                        {"installation_id": "inst-2", "channel_type": "wechat",
                                         "status": "active"}],
        alert_sink=lambda state, reason: alerts.append((state["installation_id"], reason)))
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    clock.advance(120)
    state = tracker.record_pause("inst-2", "wechat", reason="ret=-14")
    assert state["alert_state"] == "firing"
    assert "all_instances_paused" in state["alert_reason"]
    assert alerts and alerts[0][0] == "inst-2"


def test_record_resume_clears_pause_and_resolves_alert(health_db):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    clock.advance(60)
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    assert tracker.is_paused("inst-1") is True

    clock.advance(60)
    state = tracker.record_resume("inst-1", "wechat")
    assert state is not None
    assert state["paused"] is False
    assert state["alert_state"] == "resolved"
    assert state["consecutive_pauses"] >= 1
    assert state["last_resume_at"]
    assert tracker.is_paused("inst-1") is False
    assert tracker.record_resume("inst-1", "wechat") is None


def test_stale_pause_row_stays_unavailable_until_success(health_db):
    from src.domains.runtime.im.channel_health import (
        PAUSE_STATE_TTL_SECONDS, ChannelHealthTracker, health_rows)

    clock = FakeClock(time.time() - PAUSE_STATE_TTL_SECONDS - 60)
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    clock.advance(PAUSE_STATE_TTL_SECONDS + 1)
    assert tracker.is_paused("inst-1") is True, "过期暂停被当作可用（通知会继续投递）"
    assert "inst-1" in tracker.paused_ids()

    snap = tracker.state("inst-1")
    assert snap["paused"] is True, "过期不改变显式暂停态"
    assert snap["stale"] is True, "过期标识丢失：无法区分「暂停」与「状态过期」"
    assert snap["available"] is False, "过期暂停行被显示为可用（可用性未由 last_ok_at 派生）"
    assert snap["last_pause_at"], "过期行仍需保留上次暂停时间供人工核对"

    rows = [r for r in health_rows() if r.get("installation_id") == "inst-1"]
    assert rows and rows[0]["stale"] is True and rows[0]["available"] is False, \
        "健康面板把过期暂停行显示为可用"

    clock.advance(60)
    resumed = tracker.record_resume("inst-1", "wechat")
    assert resumed["paused"] is False and resumed["stale"] is False
    assert resumed["available"] is True and resumed["last_ok_at"]
    assert tracker.is_paused("inst-1") is False


def test_clear_pause_keeps_connection_but_resets_state(health_db):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    state = tracker.clear_pause("inst-1", "wechat")
    assert state["paused"] is False
    assert state["last_recover_action"] == "clear_pause"
    assert state["alert_state"] == "resolved"


def test_alert_emits_searchable_error_log(health_db, caplog):
    from src.domains.runtime.im.channel_health import ALERT_RULE, ChannelHealthTracker

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    with caplog.at_level("INFO"):
        tracker.record_pause("inst-1", "wechat", reason="ret=-14")
        clock.advance(3600)
        tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errors, "第二次暂停未升级为 ERROR 告警"
    assert any(f"alert={ALERT_RULE}" in r.getMessage() for r in errors)
    assert any("wechat_channel_unavailable" in r.getMessage() for r in errors)
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any("alert=pending" in r.getMessage() for r in warnings)



def test_hourly_log_aggregator_one_summary_per_window():
    from src.domains.runtime.im.channel_health import HourlyLogAggregator

    clock = FakeClock()
    agg = HourlyLogAggregator(window_seconds=3600, clock=clock)
    assert agg.note("inst-1", "notifystart", detail="boom") is None
    assert agg.note("inst-1", "notifystart", detail="boom") is None
    assert agg.note("inst-1", "notifystart", detail="boom") is None
    clock.advance(3600)
    summary = agg.note("inst-1", "notifystart", detail="boom")
    assert summary is not None
    assert summary["instance"] == "inst-1"
    assert summary["reason"] == "notifystart"
    assert summary["count"] == 3
    assert summary["window_start"]
    assert agg.note("inst-1", "notifystop") is None


def test_hourly_log_aggregator_flush_reports_open_window():
    from src.domains.runtime.im.channel_health import HourlyLogAggregator

    clock = FakeClock()
    agg = HourlyLogAggregator(window_seconds=3600, clock=clock)
    agg.note("inst-1", "notifystop", detail="x")
    agg.note("inst-1", "notifystop", detail="x")
    flushed = agg.flush()
    assert len(flushed) == 1 and flushed[0]["count"] == 2
    assert agg.flush() == []



class FakeSender:
    def __init__(self):
        self.started = 0
        self.stopped = 0

    def capabilities(self):
        from src.domains.runtime.im.adapters.wechat.outbound import WECHAT_CAPABILITIES
        return WECHAT_CAPABILITIES

    async def send(self, out):
        from src.domains.runtime.im.channel.message import SendResult
        return SendResult(ok=True)

    async def send_typing(self, chat_id, status=1):
        return True

    async def notify_start(self):
        self.started += 1

    async def notify_stop(self):
        self.stopped += 1


class StopLoop(Exception):
    pass


_INSTALL_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


def _cfg():
    return ChannelConfig(type=Type.WECHAT, raw={"bot_token": "bt-1", "app_id": "ib-1"})


def test_channel_pause_records_health_and_resume_clears_it(health_db):
    from src.domains.runtime.im.adapters.wechat.channel import WechatChannel
    from src.domains.runtime.im.adapters.wechat.protocol import WechatApiError
    from src.domains.runtime.im.channel.channel import ChannelError
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    metrics = FakeMetrics()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock, metrics=metrics)

    class Fetcher:
        def __init__(self):
            self.calls = 0

        async def __call__(self, cursor, timeout):
            self.calls += 1
            if self.calls == 1:
                raise WechatApiError("paused", ret=-14)
            if self.calls == 2:
                return {"msgs": [], "get_updates_buf": "c-2"}
            raise StopLoop()

    sender = FakeSender()
    ch = WechatChannel(_cfg(), sender, update_fetcher=Fetcher(), metrics=metrics,
                       health=tracker, pause_seconds=0.01)

    asyncio.run(ch.connect(CancelContext()))

    assert ch.session_paused == 1
    assert "session_paused_risk" in metrics.reasons
    assert metrics.channel_paused
    assert tracker.is_paused(ch.health_key) is True
    assert sender.stopped >= 1


def test_channel_pause_then_successful_poll_resumes(health_db):
    from src.domains.runtime.im.adapters.wechat.channel import WechatChannel
    from src.domains.runtime.im.adapters.wechat.protocol import WechatApiError
    from src.domains.runtime.im.channel.channel import ChannelError
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    cfg = ChannelConfig(type=Type.WECHAT, raw={"bot_token": "bt-1", "app_id": "ib-1"},
                        installation_id=_INSTALL_ID)

    class Fetcher:
        def __init__(self):
            self.calls = 0

        async def __call__(self, cursor, timeout):
            self.calls += 1
            if self.calls == 1:
                raise WechatApiError("paused", ret=-14)
            if self.calls == 2:
                return {"msgs": [], "get_updates_buf": "c-2"}
            raise StopLoop()

    ch = WechatChannel(cfg, FakeSender(), update_fetcher=Fetcher(), health=tracker,
                       pause_seconds=0.01)
    inst = str(cfg.installation_id)
    asyncio.run(ch.connect(CancelContext()))
    assert tracker.is_paused(inst) is True
    with pytest.raises(ChannelError):
        asyncio.run(ch.connect(CancelContext()))
    assert tracker.is_paused(inst) is False


def test_request_retry_wakes_pause_sleep_and_reissues_notifystart(health_db):
    from src.domains.runtime.im.adapters.wechat.channel import WechatChannel
    from src.domains.runtime.im.adapters.wechat.protocol import WechatApiError
    from src.domains.runtime.im.channel.channel import ChannelError
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    cfg = ChannelConfig(type=Type.WECHAT, raw={"bot_token": "bt-1", "app_id": "ib-1"},
                        installation_id=_INSTALL_ID)

    class Fetcher:
        def __init__(self):
            self.calls = 0

        async def __call__(self, cursor, timeout):
            self.calls += 1
            if self.calls == 1:
                raise WechatApiError("paused", ret=-14)
            if self.calls == 2:
                return {"msgs": [], "get_updates_buf": "c-2"}
            raise StopLoop()

    sender = FakeSender()
    ch = WechatChannel(cfg, sender, update_fetcher=Fetcher(), health=tracker,
                       pause_seconds=3600)
    inst = str(cfg.installation_id)

    async def run():
        task = asyncio.ensure_future(ch.connect(CancelContext()))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if ch.session_paused:
                break
        assert ch.session_paused == 1
        assert ch.request_retry() is True
        with pytest.raises(ChannelError):
            await asyncio.wait_for(task, timeout=5)

    asyncio.run(run())
    assert sender.started == 2
    assert tracker.is_paused(inst) is False


def test_notify_failure_logs_aggregated_per_window(health_db, caplog):
    from src.domains.runtime.im.adapters.wechat.channel import WechatChannel
    from src.domains.runtime.im.channel_health import HourlyLogAggregator

    clock = FakeClock()
    agg = HourlyLogAggregator(window_seconds=3600, clock=clock)

    class BadNotifier:
        async def notify_start(self):
            raise RuntimeError("notifystart boom")

        async def notify_stop(self):
            raise RuntimeError("notifystop boom")

    cfg = ChannelConfig(type=Type.WECHAT, raw={"bot_token": "bt-1", "app_id": "ib-1"},
                        installation_id=_INSTALL_ID)
    ch = WechatChannel(cfg, FakeSender(), client=BadNotifier(), log_agg=agg)

    async def run():
        for _ in range(3):
            await ch._notify_start()
            await ch._notify_stop()

    with caplog.at_level("INFO"):
        asyncio.run(run())
    lines = [r for r in caplog.text.splitlines() if "notifystart/notifystop" in r]
    assert len(lines) <= 1, f"同窗口内日志未聚合: {lines}"
    summary = agg.flush()
    assert {(s["reason"], s["count"]) for s in summary} == {("notifystart", 3), ("notifystop", 3)}


def test_sender_notify_failure_logs_aggregated(health_db, caplog):
    from src.domains.runtime.im.adapters.wechat.outbound import WechatSender
    from src.domains.runtime.im.channel_health import HourlyLogAggregator

    class BadClient:
        async def notify_start(self):
            raise RuntimeError("boom")

        async def notify_stop(self):
            raise RuntimeError("boom")

    agg = HourlyLogAggregator(window_seconds=3600, clock=FakeClock())
    sender = WechatSender(BadClient(), log_agg=agg)

    async def run():
        for _ in range(3):
            await sender.notify_start()
            await sender.notify_stop()

    with caplog.at_level("INFO"):
        asyncio.run(run())
    lines = [r for r in caplog.text.splitlines() if "notifystart/notifystop" in r]
    assert len(lines) <= 1
    assert {s["count"] for s in agg.flush()} == {3}



def test_engine_metrics_counts_channel_paused():
    from src.domains.runtime.im.engine.metrics import EngineMetrics

    m = EngineMetrics()
    m.record_channel_paused("inst-1")
    m.record_channel_paused("inst-1")
    snap = m.snapshot()
    assert snap["channel_paused_by_instance"]["inst-1"] == 2
    assert "channel_paused_alerts" in snap



@pytest.fixture()
def outbox_db(tmp_path, monkeypatch):
    from src.domains.runtime.im import channel_health
    from src.kernel import session_manager as SM
    path = _make_db(tmp_path, monkeypatch, name="outbox.db")
    channel_health._reset_for_tests()
    yield path
    channel_health._reset_for_tests()
    engine_wiring._reset_backend_cache()
    SM.reset_db_connection()


def test_notify_user_skips_paused_channel_and_records_degradation(outbox_db):
    from src.domains.runtime.im import notify as notify_mod
    from src.domains.runtime.im.channel_health import ChannelHealthTracker
    from tests.runtime.im.conftest import FakeChannel, FakeEngine

    eng = FakeEngine({"inst-wx": FakeChannel(), "inst-fs": FakeChannel()})
    tracker = ChannelHealthTracker(store=_store(outbox_db), instance_id="host-1",
                                   clock=FakeClock())
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")
    eng.health_tracker = tracker

    targets = [{"installation_id": "inst-wx", "channel_type": "wechat", "chat_id": "chat-wx"},
               {"installation_id": "inst-fs", "channel_type": "feishu", "chat_id": "chat-fs"}]
    notify_mod._reset_for_tests()
    res = asyncio.run(notify_mod.notify_user(1, "task", "hello", targets=targets,
                                             engine=eng, dedupe=False))
    assert res["sent"] == ["feishu"]
    assert res["skipped"]["wechat"].startswith("channel_paused")
    state = tracker.state("inst-wx")
    assert state["degraded_count"] == 1
    assert state["last_degraded_to"] == "feishu"
    assert state["last_degraded_ok"] is True


def test_notify_user_paused_without_fallback_is_recorded(outbox_db):
    from src.domains.runtime.im import notify as notify_mod
    from src.domains.runtime.im.channel_health import ChannelHealthTracker
    from src.domains.runtime.im import outbox as OB
    from tests.runtime.im.conftest import FakeChannel, FakeEngine

    eng = FakeEngine({"inst-wx": FakeChannel()})
    tracker = ChannelHealthTracker(store=_store(outbox_db), instance_id="host-1",
                                   clock=FakeClock())
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")
    eng.health_tracker = tracker

    targets = [{"installation_id": "inst-wx", "channel_type": "wechat", "chat_id": "chat-wx"}]
    notify_mod._reset_for_tests()
    res = asyncio.run(notify_mod.notify_user(1, "task", "hello", targets=targets,
                                             engine=eng, dedupe=False))
    assert res["sent"] == []
    assert res["skipped"]["wechat"] == "channel_paused"
    state = tracker.state("inst-wx")
    assert state["degraded_count"] == 1
    assert state["last_degraded_to"] == ""
    assert state["last_degraded_ok"] is False
    track = OB.out_track_id(1, "task", "", 0, "wechat", "inst-wx")
    row = OB.get_row(track)
    assert row is not None and row["status"] == "pending"



def test_channel_health_rows_exposes_state(outbox_db):
    from src.domains.runtime.im import channel_health

    tracker = channel_health.ChannelHealthTracker(store=channel_health.default_store(),
                                                  instance_id="host-1", clock=FakeClock())
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")
    rows = channel_health.health_rows()
    assert rows and rows[0]["installation_id"] == "inst-wx"
    assert rows[0]["paused"] is True
    assert rows[0]["last_pause_at"] and rows[0]["next_retry_at"]


def test_recover_channel_retry_now_wakes_channel(outbox_db):
    from src.domains.runtime.im import channel_health

    class Chan:
        retried = 0

        def request_retry(self) -> bool:
            self.retried += 1
            return True

    chan = Chan()

    class Sup:
        kicked = 0

        def channel_for(self, inst_id):
            return chan if inst_id == "inst-wx" else None

        def kick(self):
            Sup.kicked += 1

    class Eng:
        instance_id = "host-1"
        supervisor = Sup()

    tracker = channel_health.ChannelHealthTracker(store=channel_health.default_store(),
                                                  instance_id="host-1", clock=FakeClock())
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")

    res = channel_health.recover_channel("inst-wx", "retry_now", engine=Eng(), tracker=tracker)
    assert res["ok"] is True and res["action"] == "retry_now"
    assert chan.retried == 1
    state = tracker.state("inst-wx")
    assert state["last_recover_action"] == "retry_now"
    assert state["next_retry_at"]

    res = channel_health.recover_channel("inst-wx", "relogin", engine=Eng(), tracker=tracker)
    assert res["ok"] is True and Sup.kicked == 1

    res = channel_health.recover_channel("inst-wx", "clear_pause", engine=Eng(), tracker=tracker)
    assert res["ok"] is True
    assert tracker.is_paused("inst-wx") is False


def test_recover_channel_without_engine_reports_unavailable(outbox_db):
    from src.domains.runtime.im import channel_health

    res = channel_health.recover_channel("inst-wx", "retry_now", engine=None, tracker=None)
    assert res["ok"] is False
    assert res["reason"] == "engine_unavailable"


def test_im_installations_include_health_fields(outbox_db, monkeypatch):
    from src.domains.mgmt.routes import im as im_routes
    from src.domains.runtime.im import channel_health

    tracker = channel_health.ChannelHealthTracker(store=channel_health.default_store(),
                                                  instance_id="host-1", clock=FakeClock())
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, repo_key, config, status) "
        "VALUES (?,?,?,?,?,?,?)",
        ("inst-wx", "wechat", "user", "1234", "",
         json.dumps({"app_id": "ib-1", "bot_token": "bt-real"}), "active"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))
    monkeypatch.setattr(im_routes, "_connected_ids", lambda: set())
    monkeypatch.setattr(im_routes, "_lease_connected_owners", lambda: {})
    monkeypatch.setattr(im_routes, "_instance_id", lambda: "host-1")

    data = im_routes.im_installations(repo="", user={"id": "1234"})
    row = data["installations"][0]
    assert row["health"]["paused"] is True
    assert row["health"]["consecutive_pauses"] == 1
    assert row["paused"] is True
    assert row["last_pause_at"] and row["next_retry_at"]


def test_im_channel_health_endpoint(outbox_db, monkeypatch):
    from src.domains.mgmt.routes import im as im_routes
    from src.domains.runtime.im import channel_health

    tracker = channel_health.ChannelHealthTracker(store=channel_health.default_store(),
                                                  instance_id="host-1", clock=FakeClock())
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, repo_key, config, status) "
        "VALUES (?,?,?,?,?,?,?)",
        ("inst-wx", "wechat", "user", "1234", "",
         json.dumps({"app_id": "ib-1", "bot_token": "bt-real"}), "active"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))

    data = im_routes.im_channel_health(user={"id": "1234"})
    assert data["total"] == 1 and data["paused"] == 1 and data["firing"] == 1
    assert data["channels"][0]["installation_id"] == "inst-wx"


def test_im_installation_recover_endpoint(outbox_db, monkeypatch):
    from src.domains.mgmt.routes import im as im_routes
    from src.domains.runtime.im import channel_health

    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, repo_key, config, status) "
        "VALUES (?,?,?,?,?,?,?)",
        ("inst-wx", "wechat", "user", "1234", "",
         json.dumps({"app_id": "ib-1", "bot_token": "bt-real"}), "active"))
    conn.commit()
    conn.close()
    tracker = channel_health.ChannelHealthTracker(store=channel_health.default_store(),
                                                  instance_id="host-1", clock=FakeClock())
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")

    class Chan:
        def request_retry(self):
            return True

    class Sup:
        def channel_for(self, inst_id):
            return Chan()

        def kick(self):
            return True

    class Eng:
        instance_id = "host-1"
        supervisor = Sup()
        health_tracker = tracker

    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))
    monkeypatch.setattr(im_routes, "_engine", lambda: Eng())

    body = im_routes.RecoverBody(action="clear_pause")
    res = im_routes.im_installation_recover("inst-wx", body, None, user={"id": "1234"})
    assert res["ok"] is True and res["action"] == "clear_pause"
    assert res["health"]["paused"] is False

    body = im_routes.RecoverBody(action="bogus")
    with pytest.raises(Exception):
        im_routes.im_installation_recover("inst-wx", body, None, user={"id": "1234"})


def _insert_installation(db_path, inst_id, *, scope="user", owner="", repo_key=""):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, repo_key, config, status) "
        "VALUES (?,?,?,?,?,?,?)",
        (inst_id, "wechat", scope, owner, repo_key,
         json.dumps({"app_id": "ib-1", "bot_token": "bt-real"}), "active"))
    conn.commit()
    conn.close()


def test_im_channel_health_scoped_to_visible_installations(outbox_db, monkeypatch):
    from src.domains.mgmt.routes import im as im_routes
    from src.domains.runtime.im import channel_health

    tracker = channel_health.ChannelHealthTracker(store=channel_health.default_store(),
                                                  instance_id="host-1", clock=FakeClock())
    for inst in ("inst-mine", "inst-other-user", "inst-repo-ok", "inst-repo-denied"):
        tracker.record_pause(inst, "wechat", reason="ret=-14")
        tracker.record_pause(inst, "wechat", reason="ret=-14")
    _insert_installation(outbox_db, "inst-mine", scope="user", owner="1234")
    _insert_installation(outbox_db, "inst-other-user", scope="user", owner="999")
    _insert_installation(outbox_db, "inst-repo-ok", scope="repo", repo_key="gitcode:ok/repo")
    _insert_installation(outbox_db, "inst-repo-denied", scope="repo", repo_key="gitcode:no/repo")

    allowed = {"gitcode:ok/repo"}

    def fake_check(user, repo_key):
        if repo_key not in allowed:
            raise PermissionError("403")

    monkeypatch.setattr(im_routes, "check_repo_access", fake_check)
    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))

    data = im_routes.im_channel_health(user={"id": "1234"})
    ids = {c["installation_id"] for c in data["channels"]}
    assert ids == {"inst-mine", "inst-repo-ok"}, "健康面板泄露了不可见安装"
    assert data["total"] == 2 and data["paused"] == 2 and data["firing"] == 2


def test_im_outbound_scoped_to_visible_installations(outbox_db, monkeypatch):
    from src.domains.mgmt.routes import im as im_routes
    from src.domains.runtime.im import outbox as OB

    _insert_installation(outbox_db, "inst-mine", scope="user", owner="1234")
    _insert_installation(outbox_db, "inst-other-user", scope="user", owner="999")
    for inst in ("inst-mine", "inst-other-user"):
        OB.enqueue(out_track_id=OB.out_track_id(1, "task", "", 0, "wechat", inst),
                   installation_id=inst, channel_type="wechat", channel_chat_id="c-1",
                   payload={"kind": "task", "text": "x", "user_id": 1},
                   expires_at=OB.new_expiry())

    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))
    data = im_routes.im_outbound(status="", limit=50, user={"id": "1234"})
    ids = {r.get("installation_id") for r in data["outbound"]}
    assert ids == {"inst-mine"}, "outbound 明细泄露了其他用户的投递行"


def test_alert_all_instances_rule_refreshes_peer_state_from_store(health_db):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    alerts = []
    clock = FakeClock()
    provider = lambda: [{"installation_id": "inst-1", "channel_type": "wechat",
                         "status": "active"},
                        {"installation_id": "inst-2", "channel_type": "wechat",
                         "status": "active"}]
    host1 = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                 clock=clock, installations_provider=provider,
                                 alert_sink=lambda s, r: alerts.append(r))
    host1.record_pause("inst-1", "wechat", reason="ret=-14")

    clock.advance(7210)
    host2 = ChannelHealthTracker(store=_store(health_db), instance_id="host-2",
                                 clock=clock, installations_provider=provider,
                                 alert_sink=lambda s, r: alerts.append(r))
    host2.record_pause("inst-2", "wechat", reason="ret=-14")

    state = host1.record_pause("inst-1", "wechat", reason="ret=-14")
    assert state["consecutive_pauses"] == 1
    assert state["alert_state"] == "firing", "全实例规则未看到 store 里的 peer 暂停态"
    assert "all_instances_paused" in state["alert_reason"]


def test_hourly_log_aggregator_flush_outputs_single_failure():
    from src.domains.runtime.im.channel_health import HourlyLogAggregator

    clock = FakeClock()
    agg = HourlyLogAggregator(window_seconds=3600, clock=clock)
    agg.note("inst-1", "notifystop", detail="x")
    flushed = agg.flush()
    assert len(flushed) == 1, "单次失败窗口被 flush 静默丢弃"
    assert flushed[0]["count"] == 1
    assert agg.flush() == []


def test_wechat_sender_flush_outputs_pending_window(caplog):
    from src.domains.runtime.im.adapters.wechat.channel import WechatChannel
    from src.domains.runtime.im.adapters.wechat.outbound import WechatSender
    from src.domains.runtime.im.channel_health import HourlyLogAggregator

    class BadClient:
        async def notify_start(self):
            raise RuntimeError("boom")

        async def notify_stop(self):
            raise RuntimeError("boom")

    agg = HourlyLogAggregator(window_seconds=3600, clock=FakeClock())
    sender = WechatSender(BadClient(), log_agg=agg)
    cfg = ChannelConfig(type=Type.WECHAT, raw={"bot_token": "bt-1", "app_id": "ib-1"},
                        installation_id=_INSTALL_ID)
    ch = WechatChannel(cfg, sender, client=BadClient(), log_agg=HourlyLogAggregator(
        window_seconds=3600, clock=FakeClock()))

    async def run():
        await ch._notify_start()
        await sender.notify_start()

    with caplog.at_level("INFO"):
        asyncio.run(run())
        asyncio.run(ch.disconnect())
    assert sender._log_agg.pending("wechat-sender", "notifystart") == 0, \
        "disconnect 后 sender 聚合器仍有未输出窗口"
    summaries = [r.getMessage() for r in caplog.records
                 if "notifystart/notifystop" in r.getMessage() and "count=1" in r.getMessage()]
    assert summaries, "单次失败经 flush 后未落日志"


def test_outbox_consumer_defers_paused_channel_row(outbox_db):
    from src.domains.runtime.im import outbox as OB
    from src.domains.runtime.im.channel_health import ChannelHealthTracker
    from tests.runtime.im.conftest import FakeChannel, FakeEngine

    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) "
        "VALUES ('inst-1','wechat','user','1','active')")
    conn.commit()
    conn.close()
    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_lease "
        "(lease_key, channel_type, installation_id, lease_owner, updated_at) VALUES (?,?,?,?,?)",
        ("wechat:inst-1", "wechat", "inst-1", "owner-A", "2026-11-23 00:00:00"))
    conn.commit()
    conn.close()

    tracker = ChannelHealthTracker(store=_store(outbox_db), instance_id="owner-A",
                                   clock=FakeClock())
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    ch = FakeChannel()
    eng = FakeEngine({"inst-1": ch})
    eng.health_tracker = tracker

    tid = OB.out_track_id(1, "task", "gitcode:o/r", 5, "wechat", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="wechat",
               channel_chat_id="wx_1",
               payload={"kind": "task", "text": "x", "repo_key": "gitcode:o/r",
                        "issue_number": 5, "user_id": 1},
               expires_at=OB.new_expiry())
    before = OB.get_row(tid)

    consumer = OB.OutboxConsumer(eng, instance_id="owner-A")
    asyncio.run(consumer.run_once())

    assert ch.calls == 0, "暂停渠道不应真正 send"
    row = OB.get_row(tid)
    assert row["status"] == "pending", "channel_paused 行应回 pending（release_sending）"
    assert row["attempt_count"] == (before["attempt_count"] or 0), \
        "channel_paused 不算发送失败，attempt/退避不得递增"


def test_recover_route_409_when_channel_not_running(outbox_db, monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import im as im_routes
    from src.domains.runtime.im import channel_health

    _insert_installation(outbox_db, "inst-wx", scope="user", owner="1234")
    tracker = channel_health.ChannelHealthTracker(store=channel_health.default_store(),
                                                  instance_id="host-1", clock=FakeClock())
    tracker.record_pause("inst-wx", "wechat", reason="ret=-14")

    class Sup:
        def channel_for(self, inst_id):
            return None

    class Eng:
        instance_id = "host-1"
        supervisor = Sup()
        health_tracker = tracker

    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))
    monkeypatch.setattr(im_routes, "_engine", lambda: Eng())

    body = im_routes.RecoverBody(action="retry_now")
    with pytest.raises(HTTPException) as ei:
        im_routes.im_installation_recover("inst-wx", body, None, user={"id": "1234"})
    assert ei.value.status_code == 409
    assert ei.value.detail.get("reason") == "channel_not_running"
    state = tracker.state("inst-wx")
    assert state["paused"] is True and not state["last_recover_action"], \
        "409 路径不得改健康状态"


def test_recover_route_409_when_engine_unavailable(outbox_db, monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import im as im_routes

    _insert_installation(outbox_db, "inst-wx", scope="user", owner="1234")
    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))
    monkeypatch.setattr(im_routes, "_engine", lambda: None)

    body = im_routes.RecoverBody(action="retry_now")
    with pytest.raises(HTTPException) as ei:
        im_routes.im_installation_recover("inst-wx", body, None, user={"id": "1234"})
    assert ei.value.status_code == 409
    assert ei.value.detail.get("reason") == "engine_unavailable"


def test_recover_route_403_for_other_users_installation(outbox_db, monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import im as im_routes

    _insert_installation(outbox_db, "inst-wx", scope="user", owner="1234")
    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))
    monkeypatch.setattr(im_routes, "_engine", lambda: None)

    body = im_routes.RecoverBody(action="clear_pause")
    with pytest.raises(HTTPException) as ei:
        im_routes.im_installation_recover("inst-wx", body, None, user={"id": "999"})
    assert ei.value.status_code == 403



def test_notify_user_degraded_to_same_type_other_installation(outbox_db):
    from src.domains.runtime.im import notify as notify_mod
    from src.domains.runtime.im.channel_health import ChannelHealthTracker
    from tests.runtime.im.conftest import FakeChannel, FakeEngine

    eng = FakeEngine({"inst-wx1": FakeChannel(), "inst-wx2": FakeChannel()})
    tracker = ChannelHealthTracker(store=_store(outbox_db), instance_id="host-1",
                                   clock=FakeClock())
    tracker.record_pause("inst-wx1", "wechat", reason="ret=-14")
    eng.health_tracker = tracker

    targets = [{"installation_id": "inst-wx2", "channel_type": "wechat", "chat_id": "c-2"},
               {"installation_id": "inst-wx1", "channel_type": "wechat", "chat_id": "c-1"}]
    notify_mod._reset_for_tests()
    res = asyncio.run(notify_mod.notify_user(1, "task", "hello", targets=targets,
                                             engine=eng, dedupe=False))
    assert res["sent"] == ["wechat"]
    assert res["skipped"]["wechat"] == "channel_paused_degraded_to:wechat", \
        "降级文案被健康安装的 skipped 覆盖"
    state = tracker.state("inst-wx1")
    assert state["last_degraded_ok"] is True, \
        "同类型不同安装已送达，仍被记成 no_fallback"
    assert state["last_degraded_to"] == "wechat"
    healthy = tracker.state("inst-wx2")
    assert healthy["degraded_count"] == 0, \
        "健康安装被误记一次降级（按 ctype 级 skipped 判定，未按 target 标记）"
    assert healthy["last_degraded_to"] == ""


def test_request_retry_on_healthy_channel_does_not_arm_wake_gate(health_db):
    from src.domains.runtime.im.adapters.wechat.channel import WechatChannel

    ch = WechatChannel(_cfg(), FakeSender())
    ch._loop_running = True
    assert ch.request_retry() is True
    assert ch._retry_wake.is_set() is False, "未暂停时置闸会滞留到下一次暂停"



def _epoch(value: str) -> float:
    from datetime import datetime, timezone
    return datetime.strptime(str(value or ""), "%Y-%m-%d %H:%M:%S") \
        .replace(tzinfo=timezone.utc).timestamp()


def test_first_pause_keeps_local_state_when_store_has_history_row(health_db):
    from src.domains.runtime.im.channel_health import (
        ChannelHealthState, ChannelHealthTracker)

    store = _store(health_db)
    store.upsert(ChannelHealthState(installation_id="inst-1", channel_type="wechat",
                                    instance_id="host-0", paused=False,
                                    pause_count=3, consecutive_pauses=0,
                                    updated_at=1_699_000_000.0))
    clock = FakeClock(1_700_000_000.0)
    alerts = []
    tracker = ChannelHealthTracker(store=store, instance_id="host-1", clock=clock,
                                   alert_sink=lambda s, r: alerts.append(r))

    state = tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    assert state["paused"] is True
    assert tracker.is_paused("inst-1") is True, \
        "peer 重读用 store 旧对象覆盖了本次内存态（库暂停、内存健康）"
    assert tracker.paused_ids() == {"inst-1"}
    assert _store(health_db).get("inst-1").paused is True

    clock.advance(3600)
    second = tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    assert second["consecutive_pauses"] == 2, "连续暂停计数被 store 旧行重置"
    assert second["alert_state"] == "firing"
    assert alerts, "连续暂停告警未升级为 firing"
    assert tracker.is_paused("inst-1") is True


def _seed_paused_outbox(outbox_db, count: int = 1, pause_seconds: float = 3600.0):
    from src.domains.runtime.im import outbox as OB
    from src.domains.runtime.im.channel_health import ChannelHealthTracker
    from tests.runtime.im.conftest import FakeChannel, FakeEngine

    conn = sqlite3.connect(outbox_db)
    conn.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, status) "
        "VALUES ('inst-1','wechat','user','1','active')")
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_lease "
        "(lease_key, channel_type, installation_id, lease_owner, updated_at) VALUES (?,?,?,?,?)",
        ("wechat:inst-1", "wechat", "inst-1", "owner-A", "2026-11-23 00:00:00"))
    conn.commit()
    conn.close()

    clock = FakeClock(time.time())
    tracker = ChannelHealthTracker(store=_store(outbox_db), instance_id="owner-A",
                                   clock=clock)
    tracker.record_pause("inst-1", "wechat", reason="ret=-14",
                         next_retry_at=clock.now + pause_seconds)
    ch = FakeChannel()
    eng = FakeEngine({"inst-1": ch})
    eng.health_tracker = tracker
    tids = []
    for i in range(count):
        tid = OB.out_track_id(1, "task", "gitcode:o/r", 5 + i, "wechat", "inst-1")
        OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="wechat",
                   channel_chat_id="wx_1",
                   payload={"kind": "task", "text": "x", "repo_key": "gitcode:o/r",
                            "issue_number": 5 + i, "user_id": 1},
                   expires_at=OB.new_expiry())
        tids.append(tid)
    return eng, OB.OutboxConsumer(eng, instance_id="owner-A"), tids, ch


def test_released_paused_row_defers_claim_by_channel_retry_window(outbox_db):
    from src.domains.runtime.im import outbox as OB

    eng, consumer, tids, ch = _seed_paused_outbox(outbox_db, count=1, pause_seconds=3600.0)
    tid = tids[0]

    asyncio.run(consumer.run_once())
    assert ch.calls == 0, "暂停渠道不应真正 send"
    row = OB.get_row(tid)
    assert row["status"] == "pending"
    delay = _epoch(row["next_retry_at"]) - time.time()
    assert delay >= 3000, f"释放后 next_retry_at 未前移到渠道 next_retry_at（{delay:.0f}s）"
    assert OB.claim_batch("owner-A") == [], "暂停行被立刻重新认领（1s 热循环未消除）"


def test_released_paused_row_keeps_min_60s_backoff(outbox_db):
    from src.domains.runtime.im import outbox as OB

    eng, consumer, tids, ch = _seed_paused_outbox(outbox_db, count=1, pause_seconds=0.0)
    tid = tids[0]

    asyncio.run(consumer.run_once())
    row = OB.get_row(tid)
    assert row["status"] == "pending"
    delay = _epoch(row["next_retry_at"]) - time.time()
    assert 50 <= delay <= 75, f"最小退避不在 60s 量级（{delay:.0f}s）"
    assert OB.claim_batch("owner-A") == []


def test_paused_deferral_logs_once_per_window(outbox_db, caplog):
    from src.domains.runtime.im import outbox as OB

    caplog.set_level(logging.INFO)
    eng, consumer, tids, ch = _seed_paused_outbox(outbox_db, count=1)
    tid = tids[0]

    def _paused_logs() -> list:
        return [r for r in caplog.records
                if "[outbox] channel paused" in r.getMessage()]

    asyncio.run(consumer.run_once())
    assert len(_paused_logs()) == 1
    caplog.clear()
    OB.release_sending(tid)
    asyncio.run(consumer.run_once())
    assert _paused_logs() == [], "同窗口内重复刷「channel paused」INFO"


def test_recover_action_wakes_deferred_paused_rows(outbox_db):
    from src.domains.runtime.im import channel_health
    from src.domains.runtime.im import outbox as OB

    eng, consumer, tids, ch = _seed_paused_outbox(outbox_db, count=1, pause_seconds=3600.0)
    asyncio.run(consumer.run_once())
    assert OB.claim_batch("owner-A") == [], "暂停窗口内不应认领"

    res = channel_health.recover_channel("inst-1", "clear_pause",
                                        tracker=eng.health_tracker)
    assert res["ok"] is True
    assert [r["out_track_id"] for r in OB.claim_batch("owner-A")] == tids, \
        "人工恢复后 pending 行仍被 next_retry_at 挡在暂停窗口里（补投最长延迟 1h）"



def test_alert_claimed_once_across_instances_within_window(health_db, caplog):
    from src.domains.runtime.im.channel_health import (
        ALERT_RULE, ChannelHealthTracker)

    clock = FakeClock()
    alerts = []
    host1 = ChannelHealthTracker(
        store=_store(health_db), instance_id="master-002", clock=clock,
        alert_sink=lambda s, r: alerts.append(("master-002", s["installation_id"])))
    host2 = ChannelHealthTracker(
        store=_store(health_db), instance_id="master-003", clock=clock,
        alert_sink=lambda s, r: alerts.append(("master-003", s["installation_id"])))

    with caplog.at_level("INFO"):
        host1.record_pause("inst-1", "wechat", reason="ret=-14")
        clock.advance(3600)
        host1.record_pause("inst-1", "wechat", reason="ret=-14")

        clock.advance(120)
        host2.record_pause("inst-1", "wechat", reason="ret=-14")
        clock.advance(60)
        loser = host2.record_pause("inst-1", "wechat", reason="ret=-14")

    errors = [r for r in caplog.records if r.levelname == "ERROR"
              and f"alert={ALERT_RULE}" in r.getMessage()]
    assert len(errors) == 1, f"同一安装跨实例重复产出告警 ERROR: {len(errors)}"
    assert alerts == [("master-002", "inst-1")], \
        f"告警通知被重复扇出（跨实例未认领）: {alerts}"
    assert loser["alert_state"] == "firing", "从实例未反映库中 firing 归所属实例"
    assert _store(health_db).get("inst-1").alert_state == "firing"


def test_alert_claim_rearms_after_window(health_db, caplog):
    from src.domains.runtime.im.channel_health import (
        ALERT_RULE, PAUSE_ALERT_WINDOW_SECONDS, ChannelHealthTracker)

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    with caplog.at_level("INFO"):
        tracker.record_pause("inst-1", "wechat", reason="ret=-14")
        clock.advance(3600)
        tracker.record_pause("inst-1", "wechat", reason="ret=-14")
        clock.advance(int(PAUSE_ALERT_WINDOW_SECONDS) + 60)
        tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    errors = [r for r in caplog.records if r.levelname == "ERROR"
              and f"alert={ALERT_RULE}" in r.getMessage()]
    assert len(errors) == 2, "窗口外持续不可用未再次告警（渠道被永久静音）"


def test_owner_and_last_ok_persist_and_surface(health_db):
    from src.domains.runtime.im.channel_health import (
        ChannelHealthState, ChannelHealthTracker, health_rows)

    clock = FakeClock()
    tracker = ChannelHealthTracker(store=_store(health_db), instance_id="host-1",
                                   clock=clock)
    tracker.record_pause("inst-1", "wechat", reason="ret=-14")
    state = tracker._state("inst-1", "wechat")
    state.owner_id = "user-42"
    tracker._persist(state)

    reloaded = _store(health_db).get("inst-1")
    assert reloaded.owner_id == "user-42"

    clock.advance(60)
    ok = tracker.record_resume("inst-1", "wechat")
    assert ok["owner_id"] == "user-42"
    assert ok["last_ok_at"]

    rows = [r for r in health_rows() if r.get("installation_id") == "inst-1"]
    assert rows and rows[0]["owner_id"] == "user-42"
    assert rows[0]["available"] is True


def test_stale_snapshot_persist_cannot_clear_claimed_firing(health_db):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    store = _store(health_db)
    ChannelHealthTracker(store=store, instance_id="worker-a", clock=clock).record_pause(
        "inst-1", "wechat", reason="ret=-14")

    stale = store.get("inst-1")
    assert stale is not None and stale.alert_state == "pending"
    assert store.try_claim_alert("inst-1", 3600, clock.now) is True
    claimed = store.get("inst-1")
    assert claimed.alert_state == "firing"

    assert store.upsert(stale) is True
    row = store.get("inst-1")
    assert row.alert_state == "firing", "认领前的旧快照把 firing 覆盖回 pending"
    assert row.alerted_at == claimed.alerted_at, "旧快照覆盖了 alerted_at"

    resumed = store.get("inst-1")
    resumed.paused = False
    resumed.alert_state = "resolved"
    store.upsert(resumed)
    assert store.get("inst-1").alert_state == "resolved", "正常恢复必须能清除 firing"


def test_concurrent_claim_only_one_fires(health_db):
    import threading

    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    clock = FakeClock()
    seeded = _store(health_db)
    tracker0 = ChannelHealthTracker(store=seeded, instance_id="seed", clock=clock)
    tracker0.record_pause("inst-1", "wechat", reason="ret=-14")
    state = seeded.get("inst-1")
    state.consecutive_pauses = 1
    state.last_pause_at = clock.now
    state.alert_state = "pending"
    seeded.upsert(state)

    alerts = []
    trackers = [
        ChannelHealthTracker(
            store=_store(health_db), instance_id=f"worker-{i}", clock=clock,
            alert_sink=lambda s, r, i=i: alerts.append((f"worker-{i}", s["installation_id"])))
        for i in range(2)
    ]
    for t in trackers:
        t._load()
    barrier = threading.Barrier(len(trackers))

    def _run(t):
        barrier.wait()
        t.record_pause("inst-1", "wechat", reason="ret=-14")

    threads = [threading.Thread(target=_run, args=(t,)) for t in trackers]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert len(alerts) == 1, f"并发下同一安装产出多次告警通知: {alerts}"
    assert _store(health_db).get("inst-1").alert_state == "firing"


def test_sync_paused_types_treats_stale_pause_as_unavailable(health_db):
    from src.domains.runtime.im.channel_health import (
        PAUSE_STATE_TTL_SECONDS, ChannelHealthTracker)
    from src.domains.runtime.im.notify import _store_paused_types

    clock = FakeClock(time.time() - PAUSE_STATE_TTL_SECONDS - 60)
    ChannelHealthTracker(store=_store(health_db), instance_id="h",
                         clock=clock).record_pause("inst-1", "wechat", reason="ret=-14")

    paused_types, paused_insts = _store_paused_types(
        [{"installation_id": "inst-1", "channel_type": "wechat"}])
    assert "inst-1" in paused_insts, "同步入队把过期暂停行当成可用（漏降级）"
    assert "wechat" in paused_types


def test_placeholder_rows_excluded_from_channel_pause_counts(outbox_db, monkeypatch):
    from src.domains.mgmt.routes import im as im_routes
    from src.domains.runtime.im import channel_health

    tracker = channel_health.ChannelHealthTracker(store=channel_health.default_store(),
                                                  instance_id="host-1", clock=FakeClock())
    for inst in ("inst-ph", "inst-real"):
        tracker.record_pause(inst, "wechat", reason="ret=-14")
        tracker.record_pause(inst, "wechat", reason="ret=-14")
    conn = sqlite3.connect(outbox_db)
    for inst, cfg in (
        ("inst-ph", {"app_id": "ph", "bot_token": "ph"}),
        ("inst-real", {"app_id": "ib-1", "bot_token": "bt-real"}),
    ):
        conn.execute(
            "INSERT OR REPLACE INTO grape_t_channel_installation "
            "(id, channel_type, scope, owner_user_id, repo_key, config, status, legacy_app_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (inst, "wechat", "user", "1234", "", json.dumps(cfg), "active", inst))
    conn.commit()
    conn.close()
    monkeypatch.setattr(im_routes, "_db_conn", lambda: sqlite3.connect(outbox_db))
    monkeypatch.setattr(im_routes, "_engine", lambda: None)

    panel = im_routes.im_channel_health(user={"id": "1234"})
    assert {c["installation_id"] for c in panel["channels"]} == {"inst-real"}
    assert panel["paused"] == 1 and panel["firing"] == 1
    assert panel["unbound"] == 1

    status = im_routes.im_engine_status(user={"id": "1234"})
    assert status["channel_health"]["paused"] == 1
    assert status["channel_health"]["firing"] == 1
    assert status["channel_health"]["unbound"] == 1
    assert status["channel_health"]["tracked"] == 2
