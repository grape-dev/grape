"""Issue #5453：停滞通知卡片、渠道 MRU 优先、paused 降级注明、episode 幂等。

覆盖：
 1. `kind=stalled/runtime_stalled/runtime_blocked` 有专属标题 + WARNING 色；
 2. 卡片含 阶段/时长/原因/问题原文/重派入口 四要素；
 3. payload 往返（outbox 消费重投）保留上述字段；
 4. 渠道 MRU 排序 + paused 降级事实写卡片 note；
 5. `event_key`（停滞 episode）进幂等键：同 episode 不重发、新 episode 再提醒。
"""
import asyncio
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.im import notify as N
from src.domains.runtime.im.channel.capability import Capability
from tests.runtime.im.conftest import FakeChannel, FakeEngine


@pytest.fixture(scope="module", autouse=True)
def _ensure_outbox_schema():
    """测试隔离（架构守护 MR !3290 条件 3）：本文件用例经 notify_user 直打真实
    outbox 表，不得依赖其他测试/启动初始化先建 ``grape_t_channel_outbound_card``。

    幂等跑启动迁移 001+004（建渠道表 + ensure_notify_outbox_schema 补列同源），
    单独或靠前执行本文件时自建 schema，不再报 no such table。"""
    from src.domains.runtime.im import engine_wiring
    engine_wiring.run_startup_migration(engine_wiring.default_db_path())
    yield


def _fields(card):
    return dict((f[0], f[1]) for b in card.blocks if b.kind == "fields" for f in b.fields)


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_stalled_card_has_title_fields_and_retry():
    from src.domains.runtime.im.channel.card import Tone
    card = N.build_card(
        "stalled", text="停摆", repo_key="gitcode:o/r", issue_number=42,
        issue_title="给 CLI 加 JSON", stage="coding", stalled_minutes=12.4,
        reason="未交接（完成后无下一棒/未挂待审核）",
        question_text="请确认是否继续？", retry_url="https://x/app/o/r/#event/9")
    assert "流水线停滞" in card.title and "#42" in card.title
    assert card.tone == Tone.WARNING
    fields = _fields(card)
    assert fields["🧭 阶段"] == "coding"
    assert "12" in fields["⏱ 停滞时长"]
    assert "未交接" in fields["❗ 原因"]
    assert fields["❓ 问题原文"] == "请确认是否继续？"
    assert fields["📝 标题"] == "给 CLI 加 JSON"
    ids = [a.id for b in card.blocks if b.kind == "actions" for a in b.options]
    assert "retry-stage" in ids


def test_runtime_kinds_have_meta_titles():
    assert "流水线停滞" in N.build_card("runtime_stalled", text="x").title
    assert "流水线阻塞" in N.build_card("runtime_blocked", text="x").title
    assert N.build_card("stalled", text="x").title != "📢 通知"


def test_payload_roundtrip_keeps_stall_fields():
    payload = N._make_payload(
        "stalled", "停摆", "gitcode:o/r", 42, "", 1, "note",
        stage="qa", stalled_minutes=8.5, reason="结果含提问但未进入待澄清",
        question_text="请问选 A 还是 B？", retry_url="https://x/e/3")
    assert set(payload) <= set(N._PAYLOAD_KEYS)
    card, text_card = N.build_cards_from_payload(payload)
    for c in (card, text_card):
        fields = _fields(c)
        assert fields["🧭 阶段"] == "qa"
        assert "结果含提问" in fields["❗ 原因"]
        assert fields["❓ 问题原文"] == "请问选 A 还是 B？"


def test_mru_orders_recent_successful_channel_first(monkeypatch):
    monkeypatch.setattr(
        "src.domains.runtime.im.channel_health.recent_successful_channels",
        lambda uid, limit=200: ["wechat", "feishu"])
    targets = [
        {"installation_id": "i-fs", "channel_type": "feishu"},
        {"installation_id": "i-wx", "channel_type": "wechat"},
    ]
    ordered = N._order_targets_by_mru(1, targets)
    assert [t["channel_type"] for t in ordered] == ["wechat", "feishu"]


def test_mru_keeps_order_when_no_history(monkeypatch):
    monkeypatch.setattr(
        "src.domains.runtime.im.channel_health.recent_successful_channels",
        lambda uid, limit=200: [])
    targets = [{"installation_id": "a", "channel_type": "feishu"},
               {"installation_id": "b", "channel_type": "wechat"}]
    assert [t["channel_type"] for t in N._order_targets_by_mru(1, targets)] == \
        ["feishu", "wechat"]


class _Tracker:
    def __init__(self, paused_inst):
        self._paused = paused_inst
        self.degraded = []

    def is_paused(self, inst, now=None):
        return str(inst) in self._paused

    def record_degraded_delivery(self, inst, ctype, to="", ok=False):
        self.degraded.append((inst, ctype, to, ok))
        return {}


def test_paused_channel_degrades_and_card_notes_it():
    eng = FakeEngine({"inst-wx": FakeChannel(Capability.TEXT),
                      "inst-slack": FakeChannel(Capability.TEXT)})
    eng.health_tracker = _Tracker({"inst-wx"})
    targets = [
        {"installation_id": "inst-wx", "channel_type": "wechat", "chat_id": "w"},
        {"installation_id": "inst-slack", "channel_type": "slack", "chat_id": "s"},
    ]
    res = _run(N.notify_user(1, "stalled", "停摆", targets=targets, engine=eng,
                             dedupe=False, issue_number=42))
    assert res["sent"] == ["slack"]
    slack_out = eng.supervisor._channels["inst-slack"][0].sent[0]
    assert "原渠道 wechat 不可用（paused）" in slack_out.text
    assert "slack" in slack_out.text
    assert eng.health_tracker.degraded and eng.health_tracker.degraded[0][3] is True


def test_event_key_episode_dedup_and_recovery():
    eng = FakeEngine({"inst-slack": FakeChannel(Capability.TEXT)})
    targets = [{"installation_id": "inst-slack", "channel_type": "slack", "chat_id": "s"}]
    first = _run(N.notify_user(1, "stalled", "停摆", targets=targets, engine=eng,
                               issue_number=42, event_key="coding:ep1"))
    again = _run(N.notify_user(1, "stalled", "停摆", targets=targets, engine=eng,
                               issue_number=42, event_key="coding:ep1"))
    assert first["sent"] == ["slack"]
    assert again.get("skipped") == "dedupe"
    recovered = _run(N.notify_user(1, "stalled", "停摆", targets=targets, engine=eng,
                                   issue_number=42, event_key="coding:ep2"))
    assert recovered["sent"] == ["slack"]

def test_sync_enqueue_path_records_degraded_delivery(monkeypatch):
    """生产停滞路径（无事件循环 → enqueue_user_notify）也要落渠道降级记录（AC3）。"""
    from src.domains.runtime.im import channel_health

    class _SyncTracker:
        def __init__(self, store=None):
            self.degraded = []

        def record_degraded_delivery(self, inst, ctype, to="", ok=False):
            self.degraded.append((inst, ctype, to, ok))
            return {}

    tracker_holder = {}

    def _tracker_factory(*a, **kw):
        tracker_holder["t"] = _SyncTracker(**kw)
        return tracker_holder["t"]

    monkeypatch.setattr(channel_health, "ChannelHealthTracker", _tracker_factory)
    monkeypatch.setattr(channel_health, "default_store", lambda: object())
    monkeypatch.setattr(N, "_order_targets_by_mru", lambda uid, targets: targets)
    monkeypatch.setattr(N, "_store_paused_types",
                        lambda targets: (["wechat"], {"inst-wx"}))
    monkeypatch.setattr(N, "active_targets", lambda uid: [
        {"installation_id": "inst-wx", "channel_type": "wechat"},
        {"installation_id": "inst-slack", "channel_type": "slack"},
    ])
    monkeypatch.setattr(N, "p2p_chat_id", lambda inst: f"chat-{inst}")
    from src.domains.runtime.im import outbox as OB
    monkeypatch.setattr(OB, "enqueue", lambda **kw: True)

    assert N.enqueue_user_notify(
        1, "stalled", "停摆", repo_key="gitcode:o/r", issue_number=42,
        event_key="coding:ep1") is True
    assert tracker_holder["t"].degraded == [("inst-wx", "wechat", "slack", True)]


def test_handoff_alert_keeps_scope_without_issue_link():
    """Issue #5453 越界收敛：handoff_alert 仍只给事件详情，不新增 Issue 链接。"""
    card = N.build_card("handoff_alert", text="x", repo_key="gitcode:o/r",
                        issue_number=42, event_url="https://x/e/1")
    ids = [a.id for b in card.blocks if b.kind == "actions" for a in b.options]
    assert "open-event" in ids
    assert "open-issue" not in ids
