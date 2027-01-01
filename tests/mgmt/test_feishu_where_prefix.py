import os
import sys
import asyncio
import pytest
from unittest.mock import AsyncMock, patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

# 飞书 IM 属可选 extra（`pip install 'grape[im]'`），requirements-local.txt 按设计不含它。
# 缺包时下面这行模块级导入会在收集期抛 ModuleNotFoundError，把整轮 pytest 标记为
# Interrupted，连带 tests/mgmt + tests/api 的一万多条用例一条都不执行。
pytest.importorskip("lark_oapi", reason="飞书 IM 属可选 extra（grape[im]），未安装时跳过")

from src.domains.runtime.im.feishu_async import BotContext
from src.kernel.session_manager import (
    db, db_lock,
    create_conversation, get_conversation_by_im, join_feishu_chat,
)


@pytest.fixture(autouse=True)
def _clear_repo_bind_cache():
    from src.domains.runtime.im.handler_async import _repo_bind_cache
    _repo_bind_cache.clear()
    yield
    _repo_bind_cache.clear()


def _ctx(app_id="cli_nav"):
    return BotContext(app_id=app_id, app_secret="s", bot_type="chat_bot", name="chat-nav")


def _seed_chat_install(user_id, app_id, row_id=None, channel_type="feishu"):
    from src.domains.runtime.im.engine_wiring import sync_installation
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key) VALUES (?,?, '')",
                  (row_id or f"seed-{user_id}-{app_id}", user_id))
        db.commit()
    sync_installation("user", owner_user_id=str(user_id), app_id=app_id,
                      app_secret="sec", channel_type=channel_type)

def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("repo_im_group_binding", "chat_conversations", "chat_messages"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE '%navuser/%' OR repo_key LIKE '%repowhere/%'")
            except Exception:
                pass
        c.execute("DELETE FROM chat_agent_session WHERE id LIKE 'nav-%'")
        c.execute("DELETE FROM grape_t_channel_installation WHERE legacy_app_id IN ('cli_nav','cli_jason')")
        db.commit()


def _seed(bound_repo_key, conv_repo_key, title="repo 会话"):
    _clean()
    with db_lock:
        c = db.cursor()
        _seed_chat_install(1, "cli_nav", row_id="nav-sess")
        c.execute(
            "INSERT OR REPLACE INTO repo_im_group_binding (im_chat_id, repo_key, source, bind_by, im_app_id) "
            "VALUES ('nav_chat', ?, 'gitcode', 'sender_1', 'cli_nav')", (bound_repo_key,))
        db.commit()
    cid = create_conversation(1, conv_repo_key, title=title)
    join_feishu_chat("nav_chat", cid, 1)


def _run_where():
    from src.domains.runtime.im.handler_async import process_command_async
    api = AsyncMock()
    asyncio.run(process_command_async(
        _ctx(), api, "/where", "nav_chat", "sender_1", db,
        account="cli_nav", msg_id="msg_1", sender_open_id="ou_nav"))
    return api


def _card_text(api):
    if api.reply_card.called:
        return api.reply_card.call_args[0][2]
    return ""


class TestWherePrefixNormalization:

    def test_same_repo_both_prefixed_no_warning(self):
        _seed(bound_repo_key="gitcode:navuser/repo-a",
              conv_repo_key="gitcode:navuser/repo-a")
        text = _card_text(_run_where())
        assert "不一致" not in text, f"同仓库不应提示不一致，got: {text}"
        assert "仓库：navuser/repo-a" in text, "展示应去前缀（无 gitcode:）"
        _clean()

    def test_same_repo_bound_prefixed_conv_naked(self):
        _seed(bound_repo_key="gitcode:navuser/repo-b",
              conv_repo_key="navuser/repo-b")
        text = _card_text(_run_where())
        assert "不一致" not in text, f"同仓库应归一化，got: {text}"
        _clean()

    def test_same_repo_bound_naked_conv_prefixed(self):
        _seed(bound_repo_key="navuser/repo-c",
              conv_repo_key="gitcode:navuser/repo-c")
        text = _card_text(_run_where())
        assert "不一致" not in text, f"同仓库应归一化，got: {text}"
        _clean()

    def test_different_repo_still_warns(self):
        _seed(bound_repo_key="gitcode:navuser/repo-a",
              conv_repo_key="gitcode:navuser/repo-b")
        text = _card_text(_run_where())
        assert "不一致" in text, f"不同仓库应提示不一致，got: {text}"
        _clean()

    def test_unbound_no_warning(self):
        _clean()
        cid = create_conversation(1, "gitcode:navuser/repo-a", title="repo 会话")
        join_feishu_chat("nav_chat", cid, 1)
        text = _card_text(_run_where())
        assert "仓库：未绑定" in text
        assert "不一致" not in text
        _clean()