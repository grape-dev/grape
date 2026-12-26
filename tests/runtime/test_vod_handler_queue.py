import asyncio
import os
from unittest.mock import AsyncMock, patch

from src.domains.runtime.im.vod_handler_async import _execute_vod_agent


def _args():
    repo_key = "gitcode:Jason7602/test"
    agent_session = {"backend": "opencode", "skill": "vod", "skill_id": 0, "repo_gitcode_token": ""}
    conv = {"id": 0, "runtime_session_id": ""}
    evt = {"type": "vod_signal", "issue_id": "", "payload": {"im_chat_id": "chat_v1"}}
    return repo_key, agent_session, conv, evt


class TestVodHandlerQueueMode:
    def test_queue_mode_enqueues(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "queue_remote")
        with patch("src.domains.runtime.engine.service.enqueue_task", return_value="t_v") as m_enq, \
             patch("src.domains.runtime.engine.service.wait_task_terminal",
                   new=AsyncMock(return_value={"status": "completed", "exit_code": 0,
                                               "result_text": "VOD_QUEUE_OK",
                                               "usage_json": "{}"})), \
             patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.vod_handler_async.consume_stream_async") as m_consume:
            reply = asyncio.run(_execute_vod_agent(*_args()))

        assert reply == "VOD_QUEUE_OK"
        m_enq.assert_called_once()
        assert m_enq.call_args.kwargs["runtime_id"] == 1, "入队应带解析出的 runtime_id"
        assert m_enq.call_args.kwargs["agent_type"] == "vod"
        assert m_enq.call_args.kwargs["skill"] == "vod"
        m_consume.assert_not_called(), "queue 模式不应本地流式执行"

    def test_direct_mode_streams(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")

        async def _fake_consume(*a, **k):
            yield ("done", {"exit_code": 0, "text": "VOD_LOCAL_OK", "oc_session_id": "ses_v"})

        with patch("src.domains.runtime.engine.service.enqueue_task") as m_enq, \
             patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.vod_handler_async.consume_stream_async", side_effect=_fake_consume):
            reply = asyncio.run(_execute_vod_agent(*_args()))

        assert reply == "VOD_LOCAL_OK"
        m_enq.assert_not_called(), "direct 模式不应入队"

    def test_direct_mode_forwards_repo_key_to_consume_stream_async(self, monkeypatch):
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")

        async def _fake_consume(*a, **k):
            yield ("done", {"exit_code": 0, "text": "VOD_LOCAL_OK", "oc_session_id": "ses_v"})

        _tok = type("_Tok", (), {"token": "tk_fake", "level": "bot"})()
        with patch("src.kernel.token_service.resolve_repo_token", return_value=_tok), \
             patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=1), \
             patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
             patch("src.domains.runtime.im.vod_handler_async.consume_stream_async",
                   side_effect=_fake_consume) as m_consume:
            asyncio.run(_execute_vod_agent(*_args()))

        assert m_consume.call_args.kwargs["repo_key"] == "gitcode:Jason7602/test"
        assert m_consume.call_args.kwargs["event_type"] == "vod_signal"
