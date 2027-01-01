import pytest
import os
import sys
import json
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")


@pytest.fixture(autouse=True)
def _clear_chat_caches():
    try:
        from src.api.chat_task_manager import ChatTaskManager
        with ChatTaskManager._lock:
            ChatTaskManager._tasks.clear()
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.engine_select import _resolve_local_cache
        _resolve_local_cache.clear()
    except Exception:
        pass
    yield
    try:
        from src.api.chat_task_manager import ChatTaskManager
        with ChatTaskManager._lock:
            ChatTaskManager._tasks.clear()
    except Exception:
        pass


def _make_ctx(app_id="cli_chat"):
    from src.domains.runtime.im.feishu_async import BotContext
    return BotContext(app_id=app_id, app_secret="s", bot_type="chat_bot", name="chat-test")


def _drive_inner(api=None, ctx=None, text="测试执行", monkeypatch=None, **kwargs):
    from src.domains.runtime.im.handler_async import _process_chat_inner_async
    ctx = ctx or _make_ctx()
    api = api or AsyncMock()
    parsed = {
        "type": "message", "text": text, "chat_id": "chat_1",
        "message_id": "msg_1", "sender_id": "user_1", "sender_open_id": "ou_1",
    }
    asyncio.run(_process_chat_inner_async(
        ctx, api, parsed, text,
        repo_key=kwargs.pop("repo_key", "gitcode:Jason7602/test"),
        repository=kwargs.pop("repository", "Jason7602/test"),
        msg_id="msg_1", chat_id="chat_1", sess="sess-exec-test",
        history=[], oc_sid="", cc_sid="", is_new=False,
        bind_account="", exec_account="gitcode:Jason7602/test",
        **kwargs,
    ))
    return api



def _last_user_msg(task_id_key="task_id"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT content, task_id, generate_status FROM chat_messages WHERE role='user' ORDER BY id DESC LIMIT 1")
        r = c.fetchone()
    return {"content": r[0], "task_id": r[1], "generate_status": r[2]} if r else None


def _last_agent_msg():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT content, task_id, generate_status FROM chat_messages WHERE role='agent' ORDER BY id DESC LIMIT 1")
        r = c.fetchone()
    return {"content": r[0], "task_id": r[1], "generate_status": r[2]} if r else None


def _fake_consume_done(final="LOCAL_OK", exit_code=0, with_segments=True):
    async def _fake(*a, **k):
        if with_segments:
            yield ("step_start", "Step 1 started")
        yield ("text", "答")
        yield ("text", "案")
        if with_segments:
            yield ("step_finish", "Step 1 done")
        yield ("done", {"exit_code": exit_code, "text": final, "oc_session_id": "ses_new"})
    return _fake



class TestStep1TaskId:
    def test_direct_writes_user_and_agent_task_id(self, monkeypatch, public_repo_privacy):
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.engine.service.enqueue_task") as m_enq, \
             patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_consume_done()):
            api = _drive_inner(monkeypatch=monkeypatch)

        m_enq.assert_not_called(), "direct 模式不应入队"
        u = _last_user_msg()
        a = _last_agent_msg()
        assert u and u["task_id"] and u["task_id"].startswith("chat_"), "user 消息需带 chat_ 前缀 task_id"
        assert u["generate_status"] == 1, "user 消息 generate_status=1（运行中）"
        assert a and a["task_id"] == u["task_id"], "agent 回复需与 user 消息同一 task_id"
        assert a["generate_status"] == 2, "成功 reply generate_status=2"
        assert "LOCAL_OK" in a["content"]

    def test_direct_failed_sets_generate_status_3(self, monkeypatch, public_repo_privacy):
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.handler_async.consume_stream_async",
                   side_effect=_fake_consume_done(final="SOME_OUTPUT", exit_code=1)):
            api = _drive_inner(monkeypatch=monkeypatch)
        a = _last_agent_msg()
        assert a and "SOME_OUTPUT" in a["content"]
        assert a["generate_status"] == 3, "失败 reply 有文本时应 generate_status=3"

    def test_remote_writes_agent_task_id(self, monkeypatch, public_repo_privacy):
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "queue_remote")
        with patch("src.domains.runtime.engine.service.enqueue_task", return_value="t_x") as m_enq, \
             patch("src.domains.runtime.engine.service.wait_task_terminal",
                   new=AsyncMock(return_value={"status": "completed", "exit_code": 0,
                                               "result_text": "HELLO_QUEUE",
                                               "usage_json": '{"session_id": "ses_q"}'})) as m_wait, \
             patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"):
            api = _drive_inner(monkeypatch=monkeypatch)
        m_enq.assert_called_once()
        u = _last_user_msg()
        a = _last_agent_msg()
        assert u and u["task_id"].startswith("chat_")
        assert a and a["task_id"] == u["task_id"] and a["generate_status"] == 2
        assert "HELLO_QUEUE" in a["content"]



class TestStep2ChatTaskBuffer:
    def test_direct_events_land_in_chattask(self, monkeypatch, public_repo_privacy):
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        from src.api.chat_task_manager import ChatTaskManager
        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_consume_done()):
            api = _drive_inner(monkeypatch=monkeypatch)
        u = _last_user_msg()
        tid = u["task_id"]
        with ChatTaskManager._lock:
            task = ChatTaskManager._tasks.get(tid)
        assert task is not None, "ChatTask 应已注册"
        texts = [json.loads(ev) for ev in task.events if json.loads(ev).get("type") == "text"]
        assert any(("答" in t.get("text", "")) for t in texts), "text 事件应进缓冲"
        assert task.final_text == "LOCAL_OK", "done 应写入 final_text"
        assert task.status == "done", "外部驱动结束应为 done"

    def test_direct_no_duplicate_reply(self, monkeypatch, public_repo_privacy):
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_consume_done()):
            api = _drive_inner(monkeypatch=monkeypatch)
        assert api.send_card_to_user.call_count == 0, "默认不应发送占位卡"
        assert api.update_message.call_count == 0, "默认不应有增量更新"
        assert api.send_card_to_chat.call_count == 1
        args = api.send_card_to_chat.call_args[0]
        assert "LOCAL_OK" in args[2]



def _enable_dynamic(monkeypatch):
    monkeypatch.setenv("FEISHU_CHAT_DYNAMIC_CARD", "1")


class TestStep3FeishuDynamicCardDisabledByDefault:
    def test_default_off_no_placeholder_no_update(self, monkeypatch, public_repo_privacy):
        monkeypatch.delenv("FEISHU_CHAT_DYNAMIC_CARD", raising=False)
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_consume_done()):
            api = _drive_inner(monkeypatch=monkeypatch)
        assert api.send_card_to_user.call_count == 0
        assert api.update_message.call_count == 0
        assert api.send_card_to_chat.call_count == 1
        args = api.send_card_to_chat.call_args[0]
        assert "LOCAL_OK" in args[2]
        assert api.add_reaction.call_count == 1, "OK 表情为唯一受理确认"
        assert api.add_reaction.call_args[0][2] == "OK"

    def test_no_ack_bubble_in_source(self):
        import inspect
        import src.domains.runtime.im.handler_async as h
        src = inspect.getsource(h)
        assert 'reply_text(ctx, msg_id, "⏳")' not in src, "独立 ⏳ 气泡已移除，仅 OK 表情受理"
        assert "FEISHU_CHAT_DYNAMIC_CARD" in src, "Step3 开关需存在（默认关闭，env=1 可开）"


class TestStep3FeishuDynamicCardEnabled:
    def test_placeholder_then_update_then_terminal(self, monkeypatch, public_repo_privacy):
        _enable_dynamic(monkeypatch)
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_consume_done()):
            api = _drive_inner(monkeypatch=monkeypatch)
        assert api.send_card_to_user.call_count >= 1
        cast = api.send_card_to_user.call_args
        assert cast.args and len(cast.args) >= 2 and cast.args[1] == "ou_1"
        assert api.update_message.call_count >= 1, "应有节流增量 update_message"
        args = api.send_card_to_chat.call_args[0]
        assert "LOCAL_OK" in args[2]

    def test_update_message_failure_degrades(self, monkeypatch, public_repo_privacy):
        _enable_dynamic(monkeypatch)
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        api = AsyncMock()
        api.update_message.return_value = False
        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_consume_done()):
            _drive_inner(api=api, monkeypatch=monkeypatch)
        assert api.send_card_to_chat.call_count == 1
        args = api.send_card_to_chat.call_args[0]
        assert "LOCAL_OK" in args[2]

    def test_long_inline_caps_and_terminal(self, monkeypatch, public_repo_privacy):
        _enable_dynamic(monkeypatch)
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        big = "x" * 2000

        async def _fake_long(*a, **k):
            for i in range(0, len(big), 500):
                yield ("text", big[i:i + 500])
            yield ("done", {"exit_code": 0, "text": big, "oc_session_id": "ses_new"})

        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_long):
            api = _drive_inner(monkeypatch=monkeypatch)
        assert api.send_card_to_chat.call_count == 1
        args = api.send_card_to_chat.call_args[0]
        assert len(args[2]) <= 2000, "终态卡片不超单条上限"
        assert "x" in args[2]

    def test_no_update_when_no_placeholder_id(self, monkeypatch):
        _enable_dynamic(monkeypatch)
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        api = AsyncMock()
        api.send_card_to_user.return_value = ""
        with patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_consume_done()):
            _drive_inner(api=api, monkeypatch=monkeypatch)
        api.update_message.assert_not_called()
        assert api.send_card_to_chat.call_count == 1