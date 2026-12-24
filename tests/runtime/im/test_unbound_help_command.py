from __future__ import annotations

import asyncio
import sqlite3

import pytest

from test_engine_wiring import (
    FakeApi, Recorder, _backfill, _drive, _legacy_tables, _msg,
)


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
    conn.close()
    return path


@pytest.mark.parametrize("mid,help_text", [
    ("om_help_a", "/help"),
    ("om_help_b", "/帮助"),
    ("om_help_c", "help"),
])
async def test_unbound_help_command_answers_with_help_text(db_path, mid, help_text):
    rec = Recorder()
    api = FakeApi()
    engine, api = await _drive(db_path, rec, api,
                              msg=_msg(mid, help_text, sender="ou_unknown"))
    try:
        await asyncio.sleep(0.3)
        assert not any(c[0] in ("chat", "vod") for c in rec.calls)
        assert api.cards, "未绑定帮助词必须回一条消息"
        text = api.cards[-1][1]
        assert "绑定到本机器人" in text
        assert "绑定之后回复 /help" in text
        assert "请先绑定你的账号" not in text
        conn = sqlite3.connect(db_path)
        n = conn.execute(
            "SELECT COUNT(*) FROM grape_t_channel_sender_identity").fetchone()[0]
        conn.close()
        assert n == 0
    finally:
        await engine.stop()
