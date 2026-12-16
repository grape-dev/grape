"""飞书卡片发送永久不可达的分类、指标与长退避（Issue #6710）。

现象：`send_card_raw_to_chat` 对 230013（Bot has NO availability to this user）等
永久不可达错误码只记 WARNING，按卡片发送频次反复重试（实测 20 条/小时），
且非 0 code 不计 `messages_failed`、收件人无终态无升级。

本测试锁死：
- 永久不可达写 (bot, receive_id) 终态，每个收件人只有一条 ERROR、没有 WARNING；
- 退避期内不再发请求；
- 非 0 code 都计入 `messages_failed`，不可达额外计入 `messages_unreachable`；
- 230013 是用户级（不再换 open_id 重发），230002/230001 是 id 级（保留换 id 回落）；
- 发送成功即清除终态。
"""
import logging
import os
import sys
import time

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.agent import _backend_for_engine  # noqa: F401,E402
from src.domains.runtime.im import feishu_async  # noqa: E402
from src.domains.runtime.im.engine.metrics import EngineMetrics  # noqa: E402
from src.domains.runtime.im.feishu_async import (  # noqa: E402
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


async def test_user_unreachable_records_terminal_and_single_error(monkeypatch, caplog):
    session = _Session({"code": 230013, "msg": "Bot has NO availability to this user"})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_raw_to_chat(ctx, "oc_chat_1", CARD,
                                               fallback_open_id="ou_user_1")

    assert sent == ""
    # 230013 是用户级：不换 open_id 重发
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
    assert len(errors) == 1, [r.getMessage() for r in records]
    assert "230013" in errors[0].getMessage()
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


async def test_transient_code_counts_failed_and_still_falls_back(monkeypatch, caplog):
    session = _Session({"code": 230025, "msg": "message body too large"})
    api = _api(monkeypatch, session)
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        sent = await api.send_card_raw_to_chat(ctx, "oc_chat_1", CARD,
                                               fallback_open_id="ou_user_1")

    assert sent == ""
    # 瞬时错误保留两条通道回落
    assert len(session.calls) == 2
    assert ctx.metrics.messages_failed == 2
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
    assert ctx.metrics.messages_unreachable == 1
    assert ctx.metrics.messages_sent == 1


async def test_success_clears_terminal_record(monkeypatch):
    session = _Session({"code": 0, "data": {"message_id": "om_x"}})
    api = _api(monkeypatch, session)
    ctx = _ctx()
    ctx.metrics.record_unreachable("oc_chat_1", 230013, "bot_no_availability",
                                   feishu_async.FEISHU_UNREACHABLE_BACKOFF_SECONDS,
                                   now=time.time() - 2 * feishu_async.FEISHU_UNREACHABLE_BACKOFF_SECONDS)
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
    assert len(session.calls) == 1     # 退避期内不再发请求
    assert ctx.metrics.messages_failed == 1
    assert ctx.metrics.messages_unreachable == 1
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


def test_manager_health_exposes_unreachable():
    manager = BotManager()
    ctx = _ctx()
    ctx.metrics.record_unreachable("oc_chat_1", 230013, "bot_no_availability",
                                   feishu_async.FEISHU_UNREACHABLE_BACKOFF_SECONDS)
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