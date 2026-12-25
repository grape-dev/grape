import pytest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user
from src.kernel.session_manager import db, db_lock


def _fake_stream_agent(prompt, cwd, session_id="", **kw):
    yield ("step_start", "Step 1 started (session: ses_x)")
    yield ("tool_use", {"tool": "read", "input": '{"filePath": "/x/SKILL.md"}'})
    yield ("tool_use", {"tool": "bash", "input": '{"command": "curl -s https://api.gitcode.com/x"}'})
    yield ("text", "联通成功")
    yield ("done", {"exit_code": 0, "text": "联通成功", "oc_session_id": "ses_x"})


def _seed_local_engine():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=0 AND lower(name) != 'opencode'")
        c.execute("DELETE FROM chat_agent_session WHERE user_id=99901")
        row = c.execute("SELECT id FROM agent_runtimes WHERE credential_id=0 AND lower(name)='opencode'").fetchone()
        if row:
            c.execute("UPDATE agent_runtimes SET installed=1, healthy=1, status='online' WHERE id=?", (row[0],))
        else:
            c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, installed, healthy, status, scope, owner_id) "
                      "VALUES ('opencode','test-local',0,1,1,'online','global','')")
        db.commit()


@pytest.fixture
def client():
    def _fake_user():
        return {"id": 99901, "username": "tester"}
    app.dependency_overrides[get_current_user] = _fake_user
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()
    with db_lock:
        c2 = db.cursor()
        c2.execute("DELETE FROM agent_runtimes WHERE display_name='test-local'")
        c2.execute("DELETE FROM chat_agent_session WHERE user_id=99901")
        convs = c2.execute("SELECT id FROM chat_conversations WHERE user_id=99901").fetchall()
        for (cid,) in convs:
            c2.execute("DELETE FROM chat_messages WHERE conversation_id=?", (cid,))
            c2.execute("DELETE FROM chat_conversations WHERE id=?", (cid,))
        db.commit()


class TestWebChatToolUseRegression:
    def test_send_stream_handles_dict_tool_use(self, client):
        _seed_local_engine()
        with patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_fake_stream_agent):
            r = client.post("/api/chat/send/stream", json={"message": "测试", "repo_key": ""})
        assert r.status_code == 200
        body = r.text
        assert "后端错误" not in body, f"agent_worker 不应因 tool_use dict 崩溃: {body[:500]}"
        assert '"type": "done"' in body, "SSE 应包含 done 事件（含 agent 回复）"

    def test_send_handles_dict_tool_use(self, client):
        _seed_local_engine()
        with patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_fake_stream_agent):
            r = client.post("/api/chat/send", json={"message": "测试", "repo_key": ""})
        assert r.status_code == 200
        data = r.json()
        assert data.get("reply") == "联通成功", data

    def test_tool_use_logging_uses_str(self):
        from src.domains.runtime.routes import chat as chat_mod
        import inspect
        src = inspect.getsource(chat_mod)
        assert "data[:150]" not in src, "tool_use 日志不得对 data 直接切片（dict）"

    def test_send_stream_queue_mode_returns_result(self, client, monkeypatch):
        from unittest.mock import AsyncMock, patch
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "queue_remote")
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM chat_agent_session WHERE user_id=99901")
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'wt_%'")
            c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status) "
                      "VALUES ('hwt','wt-cred','wt-dev','user','99901','tester','active')")
            _cid = c.lastrowid
            c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
                      "VALUES ('opencode','opencode',?, 'online', datetime('now'), 'user', '99901', 1, 1)", (_cid,))
            _rid = c.lastrowid
            db.commit()
        from src.kernel.session_manager import set_chat_config
        set_chat_config(99901, backend="opencode-wt-dev")
        with patch("src.domains.runtime.engine.service.enqueue_task", return_value="t_q") as m_enq, \
             patch("src.domains.runtime.engine.service.wait_task_terminal",
                   new=AsyncMock(return_value={"status": "completed", "exit_code": 0,
                                               "result_text": "QUEUE_OK",
                                               "usage_json": '{"session_id": "ses_q"}'})), \
             patch("src.domains.runtime.engine.executor.stream_chat_agent") as m_sa:
            r = client.post("/api/chat/send/stream", json={"message": "测试", "repo_key": ""})

        assert r.status_code == 200
        assert "QUEUE_OK" in r.text, f"SSE 应包含任务结果: {r.text[:500]}"
        assert '"type": "done"' in r.text
        m_enq.assert_called_once()
        assert m_enq.call_args.kwargs["runtime_id"] == _rid
        m_sa.assert_not_called(), "queue 模式不应本地 stream_agent"
        with db_lock:
            c2 = db.cursor()
            c2.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE 'chat:99901%' OR id LIKE 'chat:99901%'")
            c2.execute("DELETE FROM chat_agent_session WHERE user_id=99901")
            c2.execute("DELETE FROM agent_runtimes WHERE credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'wt-%')")
            c2.execute("DELETE FROM runtime_credentials WHERE name LIKE 'wt-%'")
            db.commit()

    def test_send_stream_queue_remote_local_direct_rejected(self, client, monkeypatch):
        from unittest.mock import patch
        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "queue_remote")
        _seed_local_engine()
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT id FROM agent_runtimes WHERE credential_id=0 AND lower(name)='opencode'").fetchone()
            local_rid = row[0]
            c.execute("DELETE FROM chat_agent_session WHERE user_id=99901")
            c.execute("INSERT INTO chat_agent_session (id, user_id, runtime_id, runtime, created_at, last_active_at) "
                      "VALUES ('sess-cfg-99901', 99901, ?, 'opencode', datetime('now'), datetime('now'))", (local_rid,))
            db.commit()
        with patch("src.domains.runtime.engine.service.enqueue_task") as m_enq, \
             patch("src.domains.runtime.engine.service.wait_task_terminal") as m_wait:
            r = client.post("/api/chat/send/stream", json={"message": "测试", "repo_key": ""})
        assert r.status_code == 200
        import json as _json
        texts = []
        for line in r.text.splitlines():
            if line.startswith("data: "):
                evt = _json.loads(line[len("data: "):])
                texts.append(evt.get("text", ""))
        assert any("未配置远端引擎" in t for t in texts), f"应返回明确提示而非静默入队: {r.text[:500]}"
        assert '"type": "done"' in r.text
        m_enq.assert_not_called(), "本机直连行不得入队（无 claim 方）"
        m_wait.assert_not_called()
        with db_lock:
            c2 = db.cursor()
            c2.execute("DELETE FROM chat_agent_session WHERE user_id=99901")
            db.commit()

    def test_send_stream_direct_still_streams(self, client, monkeypatch):
        from unittest.mock import patch

        def _done_text(sse):
            import json
            for line in sse.splitlines():
                if line.startswith("data: "):
                    evt = json.loads(line[len("data: "):])
                    if evt.get("type") == "done":
                        return evt.get("text", "")
            return ""

        monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")
        _seed_local_engine()
        with patch("src.domains.runtime.engine.executor.stream_chat_agent", side_effect=_fake_stream_agent):
            r = client.post("/api/chat/send/stream", json={"message": "测试", "repo_key": ""})
        assert r.status_code == 200
        assert _done_text(r.text) == "联通成功"
        assert '"type": "done"' in r.text
