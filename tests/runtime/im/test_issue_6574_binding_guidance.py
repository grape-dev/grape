"""Issue #6574：未绑定引导与绑定失败回显的可读性/自助性。

覆盖：
  - 微信（纯文本渠道）未绑定引导为多行文本，含绑定对象、入口 /绑定、两步确认、示例、/help；
  - identity_bind 真正发文案的端到端路径：绑定失败按原因回显、no_platform_user、
    连续 db_error 到 2 次触发 /help 兜底；失败计数按发送者维度、预检不自增；
  - 命令被未绑定用户触发时的一句话提示含入口与示例。
"""
from __future__ import annotations

import asyncio
import sqlite3

import pytest

from test_engine_wiring import (
    FakeApi, Recorder, _backfill, _build_engine, _legacy_tables, _msg,
)
from src.domains.runtime.im import engine_wiring
from src.domains.runtime.im.channel.channel import CancelContext
from src.domains.runtime.im.channel.message import InboundMessage, Source
from src.domains.runtime.im.channel.types import ChatType, MsgType, Scope, Type
from src.domains.runtime.im.engine.replier import (
    Replier, bind_failure_text, binding_guide_steps,
)
from src.domains.runtime.im.engine.router import Installation
from src.domains.runtime.im.handler_async import _unbound_user_hint


class RecordingSender:
    def __init__(self):
        self.sent = []

    async def send(self, out):
        self.sent.append(out)

    def capabilities(self):
        from src.domains.runtime.im.channel.capability import Capability
        return Capability.TEXT


def _wechat_msg(text="hi", chat_type=ChatType.P2P):
    return InboundMessage(
        event_id="evt-6574", message_id="msg-6574",
        source=Source(channel_type=Type.WECHAT, chat_id="wx-1",
                      chat_type=chat_type, sender_id="wx_user"),
        type=MsgType.TEXT, text=text, command_text=text,
    )


# ---------------------------------------------------------------- 文案构造

def test_wechat_unbound_guide_is_multiline_and_actionable():
    sender = RecordingSender()
    asyncio.run(Replier(sender).send_binding_card(_wechat_msg()))
    text = sender.sent[0].text
    assert text.count("\n") >= 3, "微信无卡片，必须是多行纯文本"
    for token in ("绑定对象", "/绑定", "确认绑定", "示例", "/help"):
        assert token in text, f"未绑定引导缺少 {token}"


def test_bind_failure_reports_reason_and_help():
    scope = bind_failure_text("wechat", "scope")
    assert "绑定失败" in scope and "个人身份绑定" in scope and "/help" in scope

    db_err = bind_failure_text("wechat", "db_error")
    assert "写入绑定关系失败" in db_err and "/help" in db_err


def test_repeated_bind_failure_adds_fallback_help():
    first = bind_failure_text("wechat", "db_error", 1)
    second = bind_failure_text("wechat", "db_error", 2)
    assert "连续" not in first
    assert "连续 2 次" in second and "/help" in second


def test_classify_bind_failure_reasons():
    repo = Installation(installation_id="i", channel_type="wechat",
                        scope=Scope.REPO, owner_user_id="")
    assert engine_wiring._classify_bind_failure(repo, _wechat_msg()) == "scope"

    no_owner = Installation(installation_id="i", channel_type="wechat",
                            scope=Scope.USER, owner_user_id="")
    assert engine_wiring._classify_bind_failure(no_owner, _wechat_msg()) == "no_owner"

    ok_owner = Installation(installation_id="i", channel_type="wechat",
                            scope=Scope.USER, owner_user_id="101")
    assert engine_wiring._classify_bind_failure(ok_owner, _wechat_msg()) == "db_error"


def test_unbound_command_hint_has_entry_and_example():
    hint = _unbound_user_hint("wechat")
    assert "/绑定" in hint and "确认绑定" in hint and "示例" in hint and "/help" in hint


def test_help_and_guide_share_steps_no_drift():
    steps = binding_guide_steps("wechat")
    help_text = engine_wiring._unbound_help_text("wechat")
    for step in steps:
        assert step in help_text, f"帮助文案漂移：缺少共用步骤 {step!r}"


# ---------------------------------------------------------------- 端到端（identity_bind 真实发文案）

@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "engine.db")
    conn = sqlite3.connect(path)
    _legacy_tables(conn)
    conn.execute(
        "INSERT INTO chat_agent_session (user_id, repo_key, im_app_id, im_app_secret) "
        "VALUES (101, '', 'app_chat_1', 'sec1')")
    conn.commit()
    _backfill(conn)
    inst_id = conn.execute(
        "SELECT id FROM grape_t_channel_installation WHERE legacy_app_id='app_chat_1'"
    ).fetchone()[0]
    conn.close()
    return path, inst_id


@pytest.fixture(autouse=True)
def _pin_installation(monkeypatch, db_path):
    _, inst_id = db_path

    def _fake_lookup(db, app_id):
        if app_id != "app_chat_1":
            return None
        return {"installation_id": inst_id, "scope": "user", "owner_user_id": "101",
                "repo_key": "", "config": {"app_id": "app_chat_1"}, "status": "active"}

    monkeypatch.setattr(engine_wiring, "_lookup_installation_by_app_sync", _fake_lookup)


async def _open(db_path):
    api = FakeApi()
    engine = _build_engine(db_path[0], api, Recorder())
    await engine.start()
    await asyncio.sleep(0.1)
    ch = next(iter(engine.supervisor._channels.values()))[0]
    return engine, api, ch.cfg.inbound_handler


async def _emit(handler, mid, text, sender="ou_9"):
    exc = await handler(CancelContext(), _msg(mid, text, sender=sender))
    assert exc is None
    await asyncio.sleep(0.1)


async def test_confirm_failure_no_platform_user_reports_reason(db_path, monkeypatch):
    monkeypatch.setattr(engine_wiring, "_bind_identity_sync", lambda *a, **kw: "")
    engine, api, handler = await _open(db_path)
    try:
        await _emit(handler, "m_npu_1", "/确认绑定", sender="")
        text = api.cards[-1][1]
        assert "绑定失败" in text and "识别你的发送者身份" in text
    finally:
        await engine.stop()


async def test_repeated_db_error_escalates_to_help(db_path, monkeypatch):
    monkeypatch.setattr(engine_wiring, "_bind_identity_sync", lambda *a, **kw: "")
    engine, api, handler = await _open(db_path)
    try:
        await _emit(handler, "m_re_1", "/确认绑定", sender="ou_retry")
        assert "连续" not in api.cards[-1][1]
        await _emit(handler, "m_re_2", "/确认绑定", sender="ou_retry")
        text = api.cards[-1][1]
        assert "已连续 2 次绑定失败" in text and "/help" in text
    finally:
        await engine.stop()


async def test_distinct_senders_do_not_share_failure_counter(db_path, monkeypatch):
    monkeypatch.setattr(engine_wiring, "_bind_identity_sync", lambda *a, **kw: "")
    engine, api, handler = await _open(db_path)
    try:
        await _emit(handler, "m_ds_1", "/确认绑定", sender="ou_a")
        await _emit(handler, "m_ds_2", "/确认绑定", sender="ou_b")
        assert "连续" not in api.cards[-1][1], "不同发送者的失败不得累加成连续失败"
    finally:
        await engine.stop()


async def test_precheck_failure_does_not_accumulate(db_path, monkeypatch):
    _, inst_id = db_path

    def _repo_lookup(db, app_id):
        if app_id != "app_chat_1":
            return None
        return {"installation_id": inst_id, "scope": "repo", "owner_user_id": "",
                "repo_key": "gitcode:acme/x", "config": {"app_id": "app_chat_1"},
                "status": "active"}

    monkeypatch.setattr(engine_wiring, "_lookup_installation_by_app_sync", _repo_lookup)
    engine, api, handler = await _open(db_path)
    try:
        await _emit(handler, "m_pc_1", "/绑定", sender="ou_pre")
        await _emit(handler, "m_pc_2", "/绑定", sender="ou_pre")
        assert "连续" not in api.cards[-1][1], "预检失败未尝试写库，不应累计连续失败"
    finally:
        await engine.stop()