"""飞书卡片发送永久不可达的分类、指标与长退避（Issue #6710）。

契约（`send_card_raw_to_chat` / `send_card_to_chat`）：
- 230013/230002/230001 是永久不可达：对该 `receive_id` 写终态并进入 6h 退避，
  期间不再向该地址发请求、打 DEBUG；
- 一次投递按终局计数：回落成功的投递不计 `messages_failed` / `messages_unreachable`，
  回落失败才计一次，并对本次新写终态的收件人各打一条 ERROR；
- 230013 用户级不再换 open_id 重发；230002/230001 id 级保留换 id 回落。
"""
import logging
import os
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.im import feishu_async
from src.domains.runtime.im.engine.metrics import EngineMetrics
from src.domains.runtime.im.feishu_async import (
    BotContext, BotManager, FeishuAsync,
)

LOGGER = "devops-bot"

CARD = {"elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "待审核"}}],
        "header": {"title": {"tag": "plain_text", "content": "DevOps Bot"}}}


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class _Session:
    """按序返回预置响应，并记录每次请求的 URL / payload。"""

    def __init__(self, *payloads):
        self._payloads = list(payloads) or [{"code": 0, "data": {"message_id": "om_x"}}]
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, "kwargs": kwargs})
        payload = self._payloads[min(len(self.calls) - 1, len(self._payloads) - 1)]
        resp = _Resp(payload)

        class _Ctx:
            async def __aenter__(self):
                return resp

            async def __aexit__(self, *a):
                return False

        return _Ctx()


def _api(monkeypatch, session):
    api = FeishuAsync()

    async def _token(_ctx):
        return "t-test"

    async def _sess():
        return session

    monkeypatch.setattr(api, "_ensure_token", _token)
    monkeypatch.setattr(api, "_get_session", _sess)
    return api


def _ctx():
    return BotContext(app_id="app", app_secret="secret")


async def test_user_unreachable_records_terminal_per_recipient_error(monkeypatch, caplog):
    session = _Session({"code": 230013, "msg": "Bot has NO availability to this user"})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_raw_to_chat(ctx, "oc_chat_1", CARD,
                                               fallback_open_id="ou_user_1")

    assert sent == ""
    assert len(session.calls) == 1
    assert "receive_id_type=chat_id" in session.calls[0]["url"]

    assert ctx.metrics.messages_failed == 1
    assert ctx.metrics.messages_unreachable == 1
    record = ctx.metrics.unreachable_targets["oc_chat_1"]
    assert record["code"] == 230013
    assert record["reason"] == "bot_no_availability"
    assert record["until"] - record["at"] == feishu_async.FEISHU_UNREACHABLE_BACKOFF_SECONDS

    records = [r for r in caplog.records if r.name == LOGGER]
    errors = [r for r in records if r.levelno == logging.ERROR]
    warnings = [r for r in records if r.levelno == logging.WARNING
                and "code=230013" in r.getMessage()]
    assert len(errors) == 2, [r.getMessage() for r in records]
    assert "oc_chat_1" in ctx.metrics.unreachable_targets
    assert "ou_user_1" in ctx.metrics.unreachable_targets
    assert any("oc_chat_1" in r.getMessage() and "230013" in r.getMessage() for r in errors)
    assert any("ou_user_1" in r.getMessage() and "230013" in r.getMessage() for r in errors)
    assert warnings == []


async def test_terminal_backoff_skips_requests(monkeypatch, caplog):
    session = _Session({"code": 0, "data": {"message_id": "om_x"}})
    api = _api(monkeypatch, session)
    ctx = _ctx()
    ctx.metrics.record_unreachable("oc_chat_1", 230013, "bot_no_availability",
                                   feishu_async.FEISHU_UNREACHABLE_BACKOFF_SECONDS)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_raw_to_chat(ctx, "oc_chat_1", CARD)

    assert sent == ""
    assert session.calls == []
    assert ctx.metrics.messages_sent == 0
    assert ctx.metrics.messages_failed == 0
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_fallback_in_backoff_skips_whole_delivery(monkeypatch, caplog):
    session = _Session({"code": 0, "data": {"message_id": "om_x"}})
    api = _api(monkeypatch, session)
    ctx = _ctx()
    ctx.metrics.record_unreachable("ou_user_1", 230013, "bot_no_availability",
                                   feishu_async.FEISHU_UNREACHABLE_BACKOFF_SECONDS)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_raw_to_chat(ctx, "oc_chat_1", CARD,
                                               fallback_open_id="ou_user_1")

    assert sent == ""
    assert session.calls == []
    assert ctx.metrics.messages_failed == 0
    assert ctx.metrics.messages_unreachable == 0


async def test_transient_code_counts_failed_and_still_falls_back(monkeypatch, caplog):
    session = _Session({"code": 230025, "msg": "message body too large"})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_raw_to_chat(ctx, "oc_chat_1", CARD,
                                               fallback_open_id="ou_user_1")

    assert sent == ""
    assert len(session.calls) == 2
    assert ctx.metrics.messages_failed == 1
    assert ctx.metrics.messages_unreachable == 0
    assert ctx.metrics.unreachable_targets == {}
    assert [r for r in caplog.records if r.levelno == logging.ERROR] == []
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


async def test_id_level_unreachable_still_tries_other_id_type(monkeypatch):
    session = _Session({"code": 230002, "msg": "Bot/User can NOT be out of the chat"},
                       {"code": 0, "data": {"message_id": "om_open_id"}})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    sent = await api.send_card_raw_to_chat(ctx, "oc_chat_1", CARD,
                                           fallback_open_id="ou_user_1")

    assert sent == "om_open_id"
    assert len(session.calls) == 2
    assert "receive_id_type=open_id" in session.calls[1]["url"]
    assert "oc_chat_1" in ctx.metrics.unreachable_targets
    assert ctx.metrics.messages_unreachable == 0
    assert ctx.metrics.messages_failed == 0
    assert ctx.metrics.messages_sent == 1


async def test_success_clears_terminal_record(monkeypatch):
    session = _Session({"code": 0, "data": {"message_id": "om_x"}})
    api = _api(monkeypatch, session)
    ctx = _ctx()
    expired = time.time() - feishu_async.FEISHU_UNREACHABLE_BACKOFF_SECONDS
    ctx.metrics.unreachable_targets["oc_chat_1"] = {
        "code": 230013, "reason": "bot_no_availability",
        "at": expired, "until": expired + 60}
    assert ctx.metrics.unreachable_targets

    sent = await api.send_card_raw_to_chat(ctx, "oc_chat_1", CARD)

    assert sent == "om_x"
    assert ctx.metrics.unreachable_targets == {}
    assert ctx.metrics.messages_sent == 1


async def test_card_to_chat_keeps_230001_open_id_fallback(monkeypatch):
    """230001 在 send_card_to_chat 由 open_id 回落接住，不得判终态（P2P 私聊正常路径）。"""
    session = _Session({"code": 230001, "msg": "invalid receive_id"},
                       {"code": 0, "data": {"message_id": "om_p2p"}})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    sent = await api.send_card_to_chat(ctx, "oc_p2p", "hello", fallback_open_id="ou_user_1")

    assert sent == "om_p2p"
    assert len(session.calls) == 2
    assert "receive_id_type=open_id" in session.calls[1]["url"]
    assert ctx.metrics.unreachable_targets == {}
    assert ctx.metrics.messages_sent == 1


async def test_card_to_chat_user_unreachable_is_terminal(monkeypatch, caplog):
    session = _Session({"code": 230013, "msg": "Bot has NO availability to this user"})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_to_chat(ctx, "oc_chat_1", "hello", fallback_open_id="ou_user_1")
        assert sent == ""
        assert len(session.calls) == 1
        second = await api.send_card_to_chat(ctx, "oc_chat_1", "hello again",
                                             fallback_open_id="ou_user_1")

    assert second == ""
    assert len(session.calls) == 1
    assert ctx.metrics.messages_failed == 1
    assert ctx.metrics.messages_unreachable == 1
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 2


async def test_card_to_chat_230001_without_fallback_is_terminal(monkeypatch, caplog):
    """无 open_id 可回落时，230001 就是永久不可达：写终态、计不可达、一条 ERROR。"""
    session = _Session({"code": 230001, "msg": "invalid receive_id"})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_to_chat(ctx, "oc_p2p", "hello")
        second = await api.send_card_to_chat(ctx, "oc_p2p", "again")

    assert sent == "" and second == ""
    assert len(session.calls) == 1
    record = ctx.metrics.unreachable_targets["oc_p2p"]
    assert record["code"] == 230001
    assert ctx.metrics.messages_failed == 1
    assert ctx.metrics.messages_unreachable == 1
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


async def test_card_to_chat_230001_fallback_also_fails_is_terminal(monkeypatch, caplog):
    """回落 open_id 仍 230001：终态写在 open_id，之后不再向 open_id 发请求。"""
    session = _Session({"code": 230001, "msg": "invalid receive_id"},
                       {"code": 230001, "msg": "invalid receive_id"})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_to_chat(ctx, "oc_p2p", "hello", fallback_open_id="ou_user_1")
        assert sent == ""
        assert len(session.calls) == 2
        second = await api.send_card_to_chat(ctx, "oc_p2p", "again", fallback_open_id="ou_user_1")

    assert second == ""
    assert len(session.calls) == 2
    assert "ou_user_1" in ctx.metrics.unreachable_targets
    assert ctx.metrics.unreachable_targets["ou_user_1"]["code"] == 230001
    assert ctx.metrics.messages_failed == 1
    assert ctx.metrics.messages_unreachable == 1
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


async def test_card_to_chat_multipart_later_part_unreachable_counts(monkeypatch, caplog):
    """多段卡片后续段失败：返回非空首段 msg_id，但仍按一次投递计不可达。"""
    text = "\n".join(["z" * 600 for _ in range(11)])
    session = _Session({"code": 0, "data": {"message_id": "om_p1"}},
                       {"code": 230013, "msg": "Bot has NO availability to this user"})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_to_chat(ctx, "oc_chat_1", text)

    assert sent == "om_p1"
    assert len(session.calls) == 2
    assert ctx.metrics.messages_sent == 1
    assert ctx.metrics.messages_failed == 1
    assert ctx.metrics.messages_unreachable == 1
    assert ctx.metrics.unreachable_targets["oc_chat_1"]["code"] == 230013
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


def test_manager_health_exposes_unreachable():
    manager = BotManager()
    ctx = _ctx()
    ctx.metrics.record_unreachable("oc_chat_1", 230013, "bot_no_availability",
                                   feishu_async.FEISHU_UNREACHABLE_BACKOFF_SECONDS)
    ctx.metrics.note_unreachable()
    manager._bots["app"] = ctx

    health = manager.health_check()

    assert health["total_messages_unreachable"] == 1
    assert health["unreachable_targets"]["app"]["oc_chat_1"]["code"] == 230013


def test_engine_metrics_snapshot_counts_unreachable():
    metrics = EngineMetrics()
    metrics.record_failed()
    metrics.record_unreachable()

    snap = metrics.snapshot()

    assert snap["total_messages_failed"] == 1
    assert snap["total_messages_unreachable"] == 1