import pytest, asyncio, os, sys, unittest
from unittest.mock import AsyncMock, patch

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")


@pytest.fixture
def manager():
    from src.domains.runtime.im.feishu_async import BotManager
    m = BotManager(max_concurrent_per_bot=2)
    return m


def _seed_users_and_config():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM chat_agent_session WHERE (repo_key='' OR repo_key IS NULL) AND im_app_id!=''")
        c.execute("DELETE FROM chat_agent_session WHERE user_id IN (20001, 20002, 20003)")
        c.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE 'iso/%'")
        c.execute("DELETE FROM global_im_bot_config WHERE bot_app_id LIKE 'iso%' OR bot_app_id='test'")
        c.execute(
            "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, im_app_id, im_app_secret, im_provider) VALUES ('sess-iso-1',20001,'','iso_chat_a','secret_a','feishu')"
        )
        c.execute(
            "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, im_app_id, im_app_secret, im_provider) VALUES ('sess-iso-2',20002,'','iso_chat_b','secret_b','feishu')"
        )
        c.execute(
            "INSERT OR REPLACE INTO devops_agent_session (id, repo_key, agent_type, im_app_id, im_app_secret, im_provider) VALUES ('sess-vod-1','iso/repo-1','vod','iso_vod_1','secret_v','feishu')"
        )
        for aid, btype in [("iso_chat_a","chat_bot"),("iso_chat_b","chat_bot"),("iso_vod_1","vod_bot")]:
            c.execute("INSERT OR REPLACE INTO global_im_bot_config (bot_app_id, bot_type) VALUES (?,?)", (aid, btype))
        db.commit()


def test_load_from_db_loads_all_users():
    _seed_users_and_config()
    from src.domains.runtime.im.feishu_async import BotManager
    m = BotManager(max_concurrent_per_bot=2)

    async def run():
        with patch.object(m, "add_bot", new=AsyncMock()) as mock_add:
            await m.load_from_db()
            return mock_add.call_args_list

    calls = asyncio.run(run())
    app_ids = {c.args[0] for c in calls if c.args}
    assert "iso_chat_a" in app_ids, f"missing iso_chat_a, got {app_ids}"
    assert "iso_chat_b" in app_ids, f"missing iso_chat_b, got {app_ids}"
    assert "iso_vod_1" in app_ids, f"missing iso_vod_1, got {app_ids}"
    assert len(app_ids) == 3, f"expected 3 unique app_ids, got {app_ids}"


def test_load_from_db_dedup_same_app_id_two_users():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM chat_agent_session WHERE (repo_key='' OR repo_key IS NULL) AND im_app_id!=''")
        c.execute("DELETE FROM chat_agent_session WHERE user_id IN (20001, 20002)")
        c.execute("DELETE FROM global_im_bot_config WHERE bot_app_id LIKE 'iso%' OR bot_app_id='test'")
        c.execute("INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, im_app_id, im_app_secret, im_provider) VALUES ('sess-sh-1',20001,'','iso_shared','secret_1','feishu')")
        c.execute("INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, im_app_id, im_app_secret, im_provider) VALUES ('sess-sh-2',20002,'','iso_shared','secret_2','feishu')")
        c.execute("INSERT OR REPLACE INTO global_im_bot_config (bot_app_id, bot_type) VALUES ('iso_shared','chat_bot')")
        db.commit()

    from src.domains.runtime.im.feishu_async import BotManager
    m = BotManager(max_concurrent_per_bot=2)

    async def run():
        with patch.object(m, "add_bot", new=AsyncMock()) as mock_add:
            await m.load_from_db()
            return mock_add.call_args_list

    calls = asyncio.run(run())
    app_ids = [c.args[0] for c in calls]
    assert app_ids.count("iso_shared") == 1, f"shared app_id should start once, got {app_ids}"


def test_load_from_db_empty():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM chat_agent_session WHERE (repo_key='' OR repo_key IS NULL) AND im_app_id!=''")
        c.execute("DELETE FROM chat_agent_session WHERE user_id IN (20001, 20002, 20003)")
        c.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE 'iso/%'")
        c.execute("DELETE FROM global_im_bot_config WHERE bot_app_id LIKE 'iso%' OR bot_app_id='test'")
        db.commit()
    from src.domains.runtime.im.feishu_async import BotManager
    m = BotManager(max_concurrent_per_bot=2)

    async def run():
        with patch.object(m, "add_bot", new=AsyncMock()) as mock_add:
            await m.load_from_db()
            return mock_add.call_args_list

    calls = asyncio.run(run())
    assert calls == [], f"expected no bots, got {calls}"


def test_ensure_default_sessions_no_vod_im_injection(tmp_path, monkeypatch):
    from unittest.mock import patch as _patch
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_agent_session WHERE repo_key='iso/no-inject'")
        c.execute("DELETE FROM global_im_bot_config WHERE bot_app_id='iso_ghost_vod'")
        db.commit()

    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO global_im_bot_config (bot_app_id, bot_type) VALUES ('iso_ghost_vod','vod_bot')")
        db.commit()

    fake_cfg = {"scenes": {"default": {"mapping": {"vod": "vod", "issue": "issue"}}}}
    from src.api import session_store
    import json as _json

    monkeypatch.setattr(os.path, "exists", lambda p: True)
    with patch("builtins.open", unittest.mock.mock_open(read_data=_json.dumps(fake_cfg))):
        session_store.ensure_default_agent_sessions("iso/no-inject")

    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT im_app_id, im_app_secret FROM devops_agent_session WHERE repo_key='iso/no-inject' AND agent_type='vod'").fetchone()
        assert row, "vod session should exist"
        assert row[0] == "", f"vod im_app_id should be empty (no auto-inject), got {row[0]!r}"
        assert row[1] == "", f"vod im_app_secret should be empty, got {row[1]!r}"

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_agent_session WHERE repo_key='iso/no-inject'")
        c.execute("DELETE FROM global_im_bot_config WHERE bot_app_id='iso_ghost_vod'")
        db.commit()
