
import asyncio

from src.domains.mgmt.auth import grape_account_db

import json

import os

import sys

from unittest.mock import AsyncMock, MagicMock, patch

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")

os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")

def _make_ctx(app_id="cli_remed"):
    from src.domains.runtime.im.feishu_async import BotContext
    return BotContext(app_id=app_id, app_secret="s", bot_type="chat_bot", name="remed-test")

def _make_api_with_session():
    from src.domains.runtime.im.feishu_async import FeishuAsync
    api = FeishuAsync()
    session = MagicMock()
    api._get_session = AsyncMock(return_value=session)
    return api, session

def _http_response(payload):
    resp = MagicMock()
    resp.json = AsyncMock(return_value=payload)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp

class TestSyncRepoFeishuMapping:
    async def _run(self, members, collabs, bot_token="bot_tok"):
        from src.domains.runtime.im.feishu_async import FeishuAsync
        api = FeishuAsync()
        ctx = _make_ctx()
        api.get_chat_members = AsyncMock(return_value=members)
        from src.domains.mgmt.user import db as user_db
        with patch("src.kernel.token_service.get_repo_bot_token", return_value=bot_token):
            with patch("src.domains.runtime.im.feishu_async._fetch_gitcode_collaborators", return_value=collabs):
                matched = await api.sync_repo_feishu_mapping(ctx, "gitcode:owner/repo", "oc_b")
        return matched, api

    def test_b1_nickname_match_writes_mapping(self):
        from src.kernel.session_manager import db, db_lock
        from src.domains.mgmt.user import db as user_db
        grape_account_db.get_grape_account_by_username('zhangsan') or grape_account_db.create_grape_account('zhangsan', email=None, password='pw')
        with db_lock:
            db.cursor().execute("DELETE FROM unified_user_mapping WHERE gitcode_user='zhangsan'")
            db.commit()
        matched, _ = asyncio.run(self._run(
            members=[{"name": "张三", "open_id": "ou_b1"}],
            collabs=[{"nick_name": "张三", "username": "zhangsan"}],
        ))
        assert matched == 1
        with db_lock:
            row = db.cursor().execute(
                "SELECT gitcode_user, gitcode_nickname, feishu_open_id FROM unified_user_mapping WHERE gitcode_user='zhangsan'"
            ).fetchone()
        assert row and row[1] == "张三" and row[2] == "ou_b1"
        with db_lock:
            db.cursor().execute("DELETE FROM unified_user_mapping WHERE gitcode_user='zhangsan'")
            db.commit()

    def test_b2_no_members_returns_zero(self):
        matched, _ = asyncio.run(self._run(members=[], collabs=[]))
        assert matched == 0

    def test_b3_no_bot_token_returns_zero(self):
        from src.domains.runtime.im.feishu_async import FeishuAsync
        api = FeishuAsync()
        ctx = _make_ctx()
        api.get_chat_members = AsyncMock(return_value=[{"name": "张三", "open_id": "ou_b3"}])
        from src.domains.mgmt.user import db as user_db
        with patch.object(user_db, "get_bot_token_by_repo", return_value=""):
            with patch("builtins.open") as mock_open:
                mock_open.side_effect = FileNotFoundError
                with patch("src.domains.runtime.im.feishu_async._fetch_gitcode_collaborators") as mock_fetch:
                    matched = asyncio.run(api.sync_repo_feishu_mapping(ctx, "gitcode:owner/repo", "oc_b3"))
        assert matched == 0
        mock_fetch.assert_not_called()

    def test_b4_empty_collaborators_no_exception(self):
        matched, _ = asyncio.run(self._run(
            members=[{"name": "张三", "open_id": "ou_b4"}], collabs=[]))
        assert matched == 0

    def test_b5_writes_gitcode_nickname(self):
        from src.kernel.session_manager import db, db_lock
        from src.domains.mgmt.user import db as user_db
        grape_account_db.get_grape_account_by_username('lisi') or grape_account_db.create_grape_account('lisi', email=None, password='pw')
        with db_lock:
            db.cursor().execute("DELETE FROM unified_user_mapping WHERE gitcode_user='lisi'")
            db.commit()
        matched, _ = asyncio.run(self._run(
            members=[{"name": "李四", "open_id": "ou_b5"}],
            collabs=[{"nick_name": "李四", "username": "lisi"}],
        ))
        assert matched == 1
        with db_lock:
            row = db.cursor().execute(
                "SELECT gitcode_nickname FROM unified_user_mapping WHERE gitcode_user='lisi'"
            ).fetchone()
        assert row[0] == "李四"
        with db_lock:
            db.cursor().execute("DELETE FROM unified_user_mapping WHERE gitcode_user='lisi'")
            db.commit()

from src.domains.mgmt.auth import grape_account_db
