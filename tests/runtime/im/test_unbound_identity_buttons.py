from __future__ import annotations

import asyncio
import sqlite3

import pytest

from test_engine_wiring import FakeApi, Recorder, _backfill, _drive, _legacy_tables, _msg
from src.domains.runtime.im import engine_wiring
from src.domains.runtime.im.channel.types import ChatType


class CardApi(FakeApi):

    def __init__(self):
        super().__init__()
        self.raw_cards: list[dict] = []

    async def send_card_raw_to_chat(self, ctx, chat_id, card, fallback_open_id="", **kw):
        self.raw_cards.append(card)
        return "om_raw_card"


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


def _identity_rows(path: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT installation_id, platform_user_id, user_id "
        "FROM grape_t_channel_sender_identity").fetchall()
    conn.close()
    return rows


def _cmds(card: dict) -> list[str]:
    out = []
    for el in card.get("elements", []):
        for btn in el.get("actions", []) or []:
            out.append(str((btn.get("value") or {}).get("cmd", "")))
    return out


async def _run(db_path, mid, text, chat_type=ChatType.P2P):
    path, _ = db_path
    api = CardApi()
    engine, api = await _drive(path, Recorder(), api,
                               msg=_msg(mid, text, sender="ou_unknown", chat_type=chat_type))
    try:
        await asyncio.sleep(0.3)
        return api
    finally:
        await engine.stop()


async def test_unbound_message_gets_guide_card_with_buttons(db_path):
    api = await _run(db_path, "om_btn_1", "帮我看看这个需求")
    assert api.raw_cards, "未绑定消息必须回一张带按钮的引导卡"
    card = api.raw_cards[-1]
    assert _cmds(card) == ["/绑定", "/我是谁", "/help"]
    assert _identity_rows(db_path[0]) == []


async def test_unbound_group_message_keeps_at_hint(db_path):
    api = await _run(db_path, "om_btn_2", "在群里问一句", chat_type=ChatType.GROUP)
    assert api.raw_cards
    body = str(api.raw_cards[-1])
    assert "@我" in body and "点按钮" in body


@pytest.mark.parametrize("mid", ["om_btn_3", "om_btn_4"])
async def test_bind_word_only_asks_for_confirmation(db_path, mid, monkeypatch):
    calls: list = []

    def _spy(*a, **kw):
        calls.append(a)
        return "101"

    monkeypatch.setattr(engine_wiring, "_bind_identity_sync", _spy)
    api = await _run(db_path, mid, "/绑定")
    assert api.raw_cards, "绑定词必须先回确认卡"
    assert _cmds(api.raw_cards[-1]) == ["/确认绑定", "/取消绑定"]
    assert calls == [], "第一步不得落库"
    assert _identity_rows(db_path[0]) == []


async def test_confirm_word_calls_bind_primitive_once(db_path, monkeypatch):
    calls: list = []

    def _spy(*a, **kw):
        calls.append(a)
        return "101"

    monkeypatch.setattr(engine_wiring, "_bind_identity_sync", _spy)
    api = await _run(db_path, "om_btn_5", "/确认绑定")
    assert len(calls) == 1, "确认后必须落库一次"
    assert any("已绑定" in text for _, text in api.cards)


async def test_confirm_word_reports_failure_for_repo_scope(db_path, monkeypatch):
    monkeypatch.setattr(engine_wiring, "_bind_identity_sync", lambda *a, **kw: "")
    api = await _run(db_path, "om_btn_6", "/确认绑定")
    assert any("绑定失败" in text for _, text in api.cards)


async def test_cancel_word_writes_nothing(db_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(engine_wiring, "_bind_identity_sync",
                        lambda *a, **kw: calls.append(a) or "101")
    api = await _run(db_path, "om_btn_7", "/取消绑定")
    assert calls == []
    assert any("已取消" in text for _, text in api.cards)


async def test_whoami_for_unbound_says_not_bound(db_path):
    api = await _run(db_path, "om_btn_8", "/我是谁")
    assert any("还没有绑定" in text for _, text in api.cards)
    assert _identity_rows(db_path[0]) == []


class _UnreachableRawApi(FakeApi):
    """raw 卡片通道始终不可达：投递终局回调应把不可达事件转记到引擎指标。"""

    async def send_card_raw_to_chat(self, ctx, chat_id, card, fallback_open_id="", *,
                                    on_unreachable=None):
        if on_unreachable is not None:
            on_unreachable()
        return ""


async def test_engine_wiring_counts_unreachable_from_sender(db_path):
    path, _ = db_path
    api = _UnreachableRawApi()
    engine, api = await _drive(path, Recorder(), api,
                               msg=_msg("om_unreach", "帮我看看这个需求"))
    try:
        await asyncio.sleep(0.3)
        assert engine._metrics.messages_unreachable == 1
    finally:
        await engine.stop()